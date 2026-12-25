import type { OptimizationResultsData, OptimizationTrial } from "@/types/api";

type StudyRow = {
	number: number;
	value: number | null;
	state: string;
	datetime_start?: string | null;
	datetime_complete?: string | null;
	[column: string]: unknown;
};

type StoredStudy = Pick<OptimizationResultsData, "best_value" | "best_params"> & {
	study_dataframe: StudyRow[];
};

export function readOptimizationResults(
	results: unknown,
): OptimizationResultsData | null {
	if (!results || typeof results !== "object") return null;
	if ("trials" in results || "best_trial" in results) {
		return results as OptimizationResultsData;
	}
	if (!("study_dataframe" in results) || !Array.isArray(results.study_dataframe)) return null;

	const study = results as StoredStudy;
	let bestTrial: OptimizationTrial | null = null;
	const trials = study.study_dataframe.map((row) => {
		const params: OptimizationTrial["params"] = {};
		for (const [key, value] of Object.entries(row)) {
			if (key.startsWith("params_") &&
				(typeof value === "string" || typeof value === "boolean" ||
					(typeof value === "number" && Number.isFinite(value)))) {
				params[key.slice("params_".length)] = value;
			}
		}
		const trial: OptimizationTrial = {
			trial_number: row.number,
			value: Number.isFinite(row.value) ? row.value : null,
			datetime_start: row.datetime_start ?? null,
			datetime_complete: row.datetime_complete ?? null,
			params,
		};
		if (!bestTrial && row.state === "COMPLETE" && trial.value !== null &&
			trial.value === study.best_value && study.best_params &&
			Object.entries(study.best_params).every(([key, value]) => params[key] === value)) {
			bestTrial = trial;
		}
		return trial;
	});
	return { best_params: study.best_params, best_value: study.best_value,
		trials, best_trial: bestTrial, parameter_importance: null };
}
