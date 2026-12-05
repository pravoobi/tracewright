export interface RunSummary {
  run_id: string;
  step: string;
  backend: string;
  agent: { name: string; version: string } | null;
  model_id: string | null;
  auth_mode: string;
  prompt_template_hash: string;
  transcript_hash: string | null;
  output_hash: string | null;
  tool_call_count: number;
  denied_tool_requests: number;
  cache_hit: boolean;
  doc_version: string | null;
  started_at: string;
  finished_at: string;
}

export interface CardProvenance {
  plan: RunSummary | null;
  spec: RunSummary | null;
}

interface Props {
  run?: RunSummary | null;
  label: string;
}

/**
 * Which backend, agent and model authored an artifact (spec §4.5). Renders
 * nothing when there is no record: a card created before provenance was
 * tracked is "unknown", and showing a guess would be worse than showing nothing.
 */
export default function ProvenanceBadge({ run, label }: Props) {
  if (!run) return null;
  const who = [run.backend, run.agent ? `${run.agent.name} ${run.agent.version}` : null, run.model_id]
    .filter(Boolean)
    .join(" · ");
  const secs = Math.max(
    0,
    Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000),
  );
  return (
    <details className="text-xs text-gray-500 inline-block align-top">
      <summary className="cursor-pointer select-none">
        {label}: {who}
        {run.cache_hit ? " (cached)" : ""}
      </summary>
      <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 bg-gray-50 border rounded p-2 text-gray-600">
        <dt>Auth mode</dt><dd>{run.auth_mode}</dd>
        <dt>Duration</dt><dd>{secs}s</dd>
        <dt>Tool calls</dt><dd>{run.tool_call_count} ({run.denied_tool_requests} denied)</dd>
        {run.doc_version && (<><dt>Requirements</dt><dd>v{run.doc_version}</dd></>)}
        <dt>Prompt hash</dt><dd className="font-mono">{run.prompt_template_hash.slice(0, 12)}</dd>
        {run.transcript_hash && (<><dt>Transcript</dt><dd className="font-mono">{run.transcript_hash.slice(0, 12)}</dd></>)}
        {run.output_hash && (<><dt>Output hash</dt><dd className="font-mono">{run.output_hash.slice(0, 12)}</dd></>)}
      </dl>
    </details>
  );
}
