import assert from "node:assert/strict";
import { test } from "node:test";
import { readOptimizationResults } from "../src/lib/optimizationResults.ts";

test("reads the saved Tokyo study including trial zero and its dotted parameters", () => {
	const key = "initialization.params.sl_value";
	const first = { number: 0, value: -28.3162978096823, state: "COMPLETE",
		datetime_start: "2026-12-14T18:27:25.649665", [`params_${key}`]: 0.4360571445127933 };
	const result = readOptimizationResults({
		best_value: first.value,
		best_params: { [key]: first[`params_${key}`] },
		study_dataframe: [
			{ ...first, number: 2, state: "PRUNED" },
			first,
			{ number: 1, value: -29.606065235503454, state: "COMPLETE", [`params_${key}`]: 0.3724814912353949 },
			{ number: 3, value: null, state: "FAIL", params_missing: null },
		],
	});
	assert.deepEqual(result.trials.map((trial) => trial.trial_number), [2, 0, 1, 3]);
	assert.equal(result.best_trial.trial_number, 0);
	assert.equal(result.best_trial.value, first.value);
	assert.deepEqual(result.best_trial.params, { [key]: first[`params_${key}`] });
	assert.equal(result.trials[3].value, null);
	assert.deepEqual(result.trials[3].params, {});
});

test("keeps previously supported results and ignores unrelated task results", () => {
	const legacy = { trials: [], best_trial: null, best_params: null, best_value: null };
	assert.equal(readOptimizationResults(legacy), legacy);
	assert.equal(readOptimizationResults({ summary: {} }), null);
	assert.equal(readOptimizationResults(null), null);
});
