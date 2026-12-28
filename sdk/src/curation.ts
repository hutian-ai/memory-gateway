import { z } from "zod";
import type { GatewayTransport } from "./index.js";

const scope = z.strictObject({
  namespace: z.string().min(1).max(1024),
  id: z.uuid(),
});
export type CurationRoleScope = z.infer<typeof scope>;

// Revisions identify the source AND the precise native fact being retired.
export const curationRevision = z.object({
  id: z.uuid(),
  version: z.string().regex(/^[0-9a-f]{64}$/),
  fact: z.uuid(),
});
export const curationGroup = z.object({
  id: z.uuid(),
  sources: z.array(z.uuid()),
});
const snapshot = z.object({
  facts: z.array(
    curationRevision.extend({
      content: z.string(),
      consolidated: z.boolean(),
      failed: z.boolean(),
    }),
  ),
  groups: z.array(
    curationGroup.extend({ proofs: z.number().int().nonnegative().optional() }),
  ),
});
export type CurationState = z.infer<typeof snapshot>;
export const curationResult = z.object({
  processed: z.number().int().nonnegative(),
  created: z.number().int().nonnegative(),
  updated: z.number().int().nonnegative(),
  skipped: z.number().int().nonnegative(),
});
const progress = z.union([
  z.strictObject({ result: curationResult }),
  z.strictObject({
    step: z.uuid(),
    messages: z
      .array(
        z.object({
          role: z.enum(["user", "system", "assistant"]),
          content: z.string(),
        }),
      )
      .max(6),
    format: z.record(z.string(), z.unknown()),
  }),
]);
const continuation = z.strictObject({
  step: z.uuid(),
  answer: z.record(z.string(), z.unknown()),
});
export type CurationContinuation = z.infer<typeof continuation>;
const retired = z.object({
  results: z.array(
    z.object({
      memory_id: z.uuid(),
      status: z.enum(["invalidated", "already_invalidated"]),
    }),
  ),
});

// The path is fixed by the bound client. A role scope supplies evidence to
// the gateway, never an alternative resource, tenant or permission.
export function boundCuration(
  transport: GatewayTransport,
  path: string,
  requireWrite: () => void,
  role?: CurationRoleScope,
) {
  const role_scope = scope.optional().parse(role);
  return {
    state() {
      return transport.request(snapshot, "POST", path, {
        action: "state",
        role_scope,
      });
    },
    prepare() {
      requireWrite();
      return transport.request(
        z.object({ ready: z.literal(true) }),
        "POST",
        path,
        {
          action: "prepare",
          role_scope,
        },
      );
    },
    consolidate(next?: CurationContinuation) {
      requireWrite();
      return transport.request(progress, "POST", path, {
        action: "consolidate",
        role_scope,
        ...continuation.optional().parse(next),
      });
    },
    invalidate(revisions: readonly z.infer<typeof curationRevision>[]) {
      requireWrite();
      const batch = z
        .array(curationRevision)
        .min(1)
        .max(100)
        .refine(
          (items) =>
            new Set(items.map((item) => item.fact)).size === items.length,
        )
        .parse(revisions);
      const receipt = retired.refine(({ results }) => {
        const ids = new Set(results.map((r) => r.memory_id));
        return (
          results.length === batch.length &&
          ids.size === batch.length &&
          batch.every((ref) => ids.has(ref.fact))
        );
      });
      return transport.request(receipt, "POST", path, {
        action: "invalidate",
        role_scope,
        revisions: batch,
      });
    },
  };
}
