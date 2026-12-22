// Shapes returned by the local FastAPI control server (hc/server.py).

export type RunStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'timed_out'
  | 'cancelled'
  | 'interrupted';

export interface Artifact {
  id?: string;
  path?: string;
  name?: string;
  kind?: string;
  mime?: string;
  mime_type?: string;
  size?: number;
  url?: string;
  sha256?: string;
  created_at?: string;
  duration_seconds?: number;
  poster_id?: string;
  provenance?: { source?: string; [key: string]: unknown };
}

export interface Usage {
  input_tokens?: number | null;
  output_tokens?: number | null;
  cached_input_tokens?: number | null;
  total_tokens?: number | null;
  reasoning_tokens?: number | null;
  uncached_input_tokens?: number | null;
  cache_creation_input_tokens?: number | null;
  cost_usd?: number | null;
  cost_basis?: string;
  coverage?: string;
  accounting_source?: string;
}

export interface Estimate {
  cost_usd?: number | null;
  observed_cost_usd?: number | null;
  coverage?: string;
  estimated_usd_min?: number | null;
  estimated_usd_max?: number | null;
  priced_as?: string;
  range_reason?: string;
  warnings?: string[];
  components?: unknown;
}

export interface Check {
  id?: string;
  name?: string;
  type?: string;
  status?: string;
  passed?: boolean;
  detail?: string;
  message?: string;
  description?: string;
  error?: string;
  scope?: string;
  source?: string;
  url?: string;
  checked_at?: string;
  evidence_id?: string;
  video_evidence_id?: string;
  video?: { status?: string; error?: string };
}

export interface Validation {
  status?: string;
  scope?: string;
  checks?: Check[];
  browser_checks?: Check[];
}

export interface Launch {
  command: string[];
  kind?: 'web' | 'terminal';
  cwd?: string;
  source?: string;
  port?: number | null;
  port_env?: string;
}

export type PresentationKind = 'page' | 'image' | 'web' | 'terminal' | 'unavailable' | 'pending';

export interface Presentation {
  kind: PresentationKind;
  source?: string | null;
  reason?: string;
  warnings?: string[];
  target?: Artifact | null;
  launch?: Launch | null;
  can_start?: boolean;
  can_capture?: boolean;
  can_record_video?: boolean;
}

export interface AppState {
  status?: string;
  url?: string;
  command?: string[];
  cwd?: string;
  source?: string;
  error?: string | null;
  message?: string;
}

export interface CleanupReport {
  bytes_freed?: number;
  paths?: { path: string; bytes: number; files?: number }[];
  paths_truncated?: boolean;
  dependency_dirs?: string[];
  kept_scripts?: string[];
  errors?: { path: string; error: string }[];
  episode_tmpdir?: { path: string; bytes: number };
}

export interface ConversationEntry {
  id?: string;
  role: 'user' | 'assistant' | 'tool' | 'status';
  text?: string;
  tool_name?: string;
  tool_input?: string;
  tool_output?: string;
  tool_status?: string;
  timestamp?: string;
  raw?: string;
  truncated?: boolean;
}

export interface Conversation {
  version: number;
  entries: ConversationEntry[];
  source?: string;
  truncated?: boolean;
  warnings?: string[];
  events_read?: number;
  hidden_events?: number;
}

export interface DependencyRecord {
  path: string;
  sha256?: string;
  exit_code?: number | null;
  duration_seconds?: number;
}

export interface HostToolsRecord {
  tools?: Record<string, string>;
  invocations?: number;
}

export interface Provenance {
  case_revision?: string;
  dependency_script?: DependencyRecord;
  host_tools?: HostToolsRecord;
  [key: string]: unknown;
}

export interface ExecutionMetrics {
  source?: string;
  scope?: string;
  harness_duration_ms?: number;
  api_duration_ms?: number;
  harness_turns?: number;
}

export interface Telemetry {
  execution_metrics?: ExecutionMetrics;
  permission_denials?: unknown[];
  subagent_stats?: { spawned?: number };
}

export interface Run {
  id: string;
  case_id: string;
  case_title?: string;
  case_revision?: string;
  profile_id?: string;
  harness?: string;
  model?: string;
  effort?: string;
  status: RunStatus;
  created_at?: string;
  started_at?: string | null;
  finished_at?: string | null;
  duration_seconds?: number | null;
  exit_code?: number | null;
  error?: string | null;
  /** Claude Code's API error messages, each with the request ID needed to report it. */
  api_errors?: { message: string; request_id: string | null }[];
  session_id?: string | null;
  usage?: Usage;
  estimate?: Estimate;
  validation?: Validation;
  artifacts?: Artifact[];
  /** Present when more files matched the case patterns than the archive keeps. */
  artifact_capture?: { limit: number; omitted: number };
  evidence?: Artifact[];
  portability?: { images_only?: boolean; [key: string]: unknown };
  presentation?: Presentation;
  app?: AppState | null;
  provenance?: Provenance;
  telemetry?: Telemetry;
  settings?: {
    timeout_seconds?: number;
    budget_override?: { case_timeout_seconds: number; timeout_seconds: number };
  };
  case_snapshot?: Case;
  workspace_cleanup?: CleanupReport;
  retry_of?: string;
  retry_reason?: string | null;
  recovery?: { retry_run_id?: string; reason?: string | null };
  warnings?: string[];
  queued_configuration_changes?: unknown;
  environment_interventions?: unknown;
  // Detail endpoint only.
  prompt?: string;
  prompt_snapshot?: string | { prompt?: string };
  log_tail?: string;
  workspace?: string;
  download_url?: string;
  conversation?: Conversation;
}

export interface HostToolSpec {
  name: string;
  env?: Record<string, string>;
}

export interface Case {
  id: string;
  concurrency?: 'serial' | 'parallel';
  title?: string;
  summary?: string;
  suite?: string;
  tags?: string[];
  data_scope?: string;
  timeout_seconds?: number;
  budget_reason?: string;
  artifact_patterns?: string[];
  hero_images?: string[];
  hero_fit?: 'contain' | 'cover';
  markdown?: string;
  prompt?: string;
  revision?: string;
  dependency_script?: string;
  host_tools?: (string | HostToolSpec)[];
}

export interface Profile {
  id: string;
  name?: string;
  harness: string;
  model: string;
  effort?: string;
}

export interface Harness {
  id: string;
  name?: string;
  installed?: boolean;
  available?: boolean;
  binary?: string | null;
  version?: string;
  efforts?: string[];
  notes?: string;
  description?: string;
  error?: string;
}

export interface Pricing {
  priced_as?: string;
  provider_id?: string;
  source?: string;
  notes?: string;
  input_per_million?: number | null;
  output_per_million?: number | null;
  cache_read_per_million?: number | null;
  cache_write_per_million?: number | null;
  cache_write_1h_per_million?: number | null;
  long_context_threshold?: number | null;
  long_context_input_multiplier?: number | null;
  long_context_output_multiplier?: number | null;
}

export interface Capabilities {
  video_capture?: boolean;
  max_video_seconds?: number;
  origin_retaining_artifact_previews?: boolean;
}

export interface Overview {
  cases: Case[];
  runs: Run[];
  profiles: Profile[];
  harnesses: Harness[];
  suites: Record<string, string[]>;
  pricing: Record<string, Pricing>;
  capabilities: Capabilities;
}

export interface Session {
  token: string;
  artifact_origin: string;
  capabilities: Capabilities;
}

export interface SubmitRunsRequest {
  case_ids: string[];
  tags?: string[];
  exclude_tags?: string[];
  profile_ids?: string[];
  harness?: string;
  model?: string;
  effort?: string;
  timeout_seconds?: number;
  retry_of?: string;
  retry_reason?: string;
}

export type VideoMetric = 'cost' | 'tokens' | 'none';

export interface ComparisonVideoSide {
  run_id: string | null;
  path: string | null;
  price: string | null;
}

export interface ComparisonVideoSegment {
  case_id: string;
  sides: ComparisonVideoSide[];
}

export interface ComparisonVideoRequest {
  labels: string[];
  metric: VideoMetric;
  segments: ComparisonVideoSegment[];
  start_apps: boolean;
  segment_seconds: number | null;
  show_runtime: boolean;
  include_audio: boolean;
  refresh_recordings: boolean;
}

export interface ComparisonVideo {
  id: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  created_at: string;
  labels: string[];
  metric?: VideoMetric;
  show_price: boolean;
  show_runtime?: boolean;
  has_audio?: boolean;
  segment_seconds?: number | null;
  cases: string[];
  segments_done: number;
  segments_total: number;
  stage?: 'queued' | 'recording' | 'composing';
  start_apps?: boolean;
  notes?: string[];
  url: string;
  file_name: string;
  duration_seconds?: number;
  error: string | null;
}
