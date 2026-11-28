import { Step } from "./step";
import { VevalExecutionContext, isInjectedFault, isServedError } from "./context";
import { SnapshotComparer, SnapshotData, SnapshotOptions } from "./snapshots";

export interface ITraceAssertion {
  evaluate(ctx: VevalExecutionContext): Promise<string | null>;
}

export interface JudgeResult {
  score: number;
  passed: boolean;
  reasoning: string;
  threshold?: number;
}

export interface JudgeOptions {
  /** Must be in the provider's current model catalog, or the judge call fails. */
  model?: string;
  /** Pass/fail cutoff on the 0.0-1.0 score. Defaults server-side to 0.7 if omitted. */
  threshold?: number;
  /** An example of an output that fully satisfies the rubric, included in the grading prompt. */
  referenceOutput?: unknown;
  /**
   * Number of independent grading calls to average via median, for self-consistency.
   * Clamped server-side to [1, 5]. Each sample is billed, so higher values cost proportionally more.
   */
  samples?: number;
}

export interface JudgeableSdk {
  judgeAsync(criteria: string, ctx: VevalExecutionContext, options?: JudgeOptions): Promise<JudgeResult>;
}

/** Anything that can load a stored snapshot baseline by name (VevalSdk, VevalTestSdk). */
export interface SnapshotSource {
  getSnapshotAsync(snapshotName: string): Promise<SnapshotData | null>;
}

function flattenSteps(steps: readonly Step[]): Step[] {
  const result: Step[] = [];
  for (const s of steps) {
    result.push(s);
    result.push(...flattenSteps(s.children));
  }
  return result;
}

export const TraceAssert = {
  maxSteps(max: number): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const count = flattenSteps(ctx.steps).length;
        return count > max ? `MaxSteps: expected at most ${max} steps, got ${count}` : null;
      },
    };
  },

  /**
   * Fails when the step was attempted more than `max` times in total, counting its first failed call (an error, or an
   * injected fault from `ReplayOptions.faults`, malformed outputs included) and every later call with the same input,
   * compared as replay matches recordings (key order and the step's `ignore_input_fields` aside). Calls with other
   * inputs are separate calls, not retries. `maxAttempts("search", 2)` allows the failed call and one retry. A step
   * that never failed fails the assertion, since there were no attempts to count.
   */
  maxAttempts(stepName: string, max: number): ITraceAssertion {
    if (!(max >= 1)) throw new RangeError("maxAttempts counts the failed call, so it is at least 1.");
    return {
      async evaluate(ctx) {
        const calls = flattenSteps(ctx.steps).filter((s) => s.name === stepName);
        const firstFailure = calls.findIndex((s) => s.status === "error" || isInjectedFault(s));
        if (firstFailure < 0)
          return calls.length === 0
            ? `MaxAttempts: '${stepName}' was never called`
            : `MaxAttempts: '${stepName}' never failed in ${calls.length} call(s), so there were no attempts to count`;
        const key = ctx.attemptKey(stepName, calls[firstFailure].input);
        const attempts = calls.slice(firstFailure).filter((s) => ctx.attemptKey(stepName, s.input) === key).length;
        return attempts > max
          ? `MaxAttempts: expected at most ${max} attempt(s) of '${stepName}' (its first failed call and retries ` +
            `with the same input), got ${attempts}`
          : null;
      },
    };
  },

  noErrors(): ITraceAssertion {
    return {
      async evaluate(ctx) {
        // An error replay served (an injected fault, or a recorded failure replayed) is the test's input, not a
        // failure of the code under test.
        const errors = flattenSteps(ctx.steps).filter((s) => s.status === "error" && !isServedError(s));
        return errors.length > 0
          ? `NoErrors: found ${errors.length} step(s) with error status: ${errors.map((s) => s.name).join(", ")}`
          : null;
      },
    };
  },

  stepExists(stepName: string): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const found = flattenSteps(ctx.steps).some((s) => s.name === stepName);
        return found ? null : `StepExists: step '${stepName}' not found`;
      },
    };
  },

  maxCost(maxCost: number): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const total = flattenSteps(ctx.steps).reduce((sum, s) => sum + (s.costUsd ?? 0), 0);
        return total > maxCost ? `MaxCost: expected at most ${maxCost}, got ${total}` : null;
      },
    };
  },

  maxDuration(maxMs: number): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const total = flattenSteps(ctx.steps).reduce((sum, s) => sum + (s.durationMs ?? 0), 0);
        return total > maxMs ? `MaxDuration: expected at most ${maxMs}ms, got ${total}ms` : null;
      },
    };
  },

  outputContains(expected: string): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const found = flattenSteps(ctx.steps).some(
          (s) => s.output != null && String(s.output).includes(expected)
        );
        return found ? null : `OutputContains: no step output contains '${expected}'`;
      },
    };
  },

  toolCalled(toolName: string): ITraceAssertion {
    return {
      async evaluate(ctx) {
        const found = flattenSteps(ctx.steps).some(
          (s) => s.type === "tool" && s.name === toolName
        );
        return found ? null : `ToolCalled: no tool step named '${toolName}' was found`;
      },
    };
  },

  /**
   * Scores the trace's output against a rubric using an LLM judge, evaluated server-side.
   * The third argument accepts either a model name string (legacy shorthand) or a full
   * JudgeOptions object with threshold/referenceOutput/samples.
   */
  judge(veval: JudgeableSdk, criteria: string, modelOrOptions?: string | JudgeOptions): ITraceAssertion {
    const options: JudgeOptions | undefined =
      typeof modelOrOptions === "string" ? { model: modelOrOptions } : modelOrOptions;
    return {
      async evaluate(ctx) {
        let result: JudgeResult;
        try {
          result = await veval.judgeAsync(criteria, ctx, options);
        } catch (err) {
          // Never let a network/API failure during judging silently pass a test.
          const message = err instanceof Error ? err.message : String(err);
          return `Judge: evaluation failed — ${message}`;
        }

        ctx.recordJudgment(criteria, result.score, result.passed, result.reasoning);

        if (result.passed) return null;
        return `Judge: ${criteria} (score ${result.score.toFixed(2)}) — ${result.reasoning}`;
      },
    };
  },

  /**
   * Fails when the run's step sequence or step inputs differ from the snapshot — e.g. a changed prompt,
   * a dropped or repeated call. Pass a SnapshotData, or (sdk, name) to load a stored baseline; a missing
   * baseline fails the assertion.
   */
  matchesSnapshot(
    snapshotOrSource: SnapshotData | SnapshotSource,
    nameOrOptions?: string | SnapshotOptions,
    options?: SnapshotOptions
  ): ITraceAssertion {
    const byName = typeof nameOrOptions === "string";
    const name = byName ? (nameOrOptions as string) : (snapshotOrSource as SnapshotData).name;
    const opts = byName ? options : (nameOrOptions as SnapshotOptions | undefined);
    return {
      async evaluate(ctx) {
        let snapshot: SnapshotData | null;
        try {
          snapshot = byName
            ? await (snapshotOrSource as SnapshotSource).getSnapshotAsync(name!)
            : (snapshotOrSource as SnapshotData);
        } catch (err) {
          // A baseline we couldn't load must fail loudly, never pass vacuously.
          const message = err instanceof Error ? err.message : String(err);
          return `MatchesSnapshot: could not load snapshot '${name}' — ${message}`;
        }
        if (!snapshot) return `MatchesSnapshot: no snapshot named '${name}'. Save one with saveSnapshotAsync first.`;

        const diff = SnapshotComparer.compare(snapshot, ctx, opts);
        return diff.has_changes ? "MatchesSnapshot: " + diff.summary(name ?? snapshot.name) : null;
      },
    };
  },
};
