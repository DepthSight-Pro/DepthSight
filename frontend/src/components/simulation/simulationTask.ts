export const readSimulationResult = async (
	response: Response,
	apiBase: string,
	token: string | null | undefined,
	signal?: AbortSignal,
) => {
	const submitted = await response.json();
	if (response.status !== 202) return submitted;
	while (!signal?.aborted) {
		await new Promise((resolve) => window.setTimeout(resolve, 2000));
		const statusResponse = await fetch(
			`${apiBase}/api/v1/tasks/${encodeURIComponent(submitted.task_id)}`,
			{ headers: token ? { Authorization: `Bearer ${token}` } : {}, signal },
		);
		if (!statusResponse.ok) {
			const error = await statusResponse.json().catch(() => null);
			throw new Error(error?.detail || `HTTP ${statusResponse.status}`);
		}
		const { data } = await statusResponse.json();
		if (data.status === "SUCCESS") return data.results;
		if (data.status === "FAILURE" || data.status === "REVOKED") {
			throw new Error(data.error_message || data.status);
		}
	}
	signal?.throwIfAborted();
};
