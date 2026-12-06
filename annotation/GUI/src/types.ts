export type Dataset = 'posts' | 'replies';
export type DecisionState = 'unreviewed' | 'annotated' | 'skipped';

export type RecordView = Readonly<{
  index: number;
  text: string;
  timestamp: string;
  state: DecisionState;
  label: string | null;
}>;

export type Progress = Readonly<{
  total: number;
  eligible: number;
  invalid: number;
  annotated: number;
  skipped: number;
  unreviewed: number;
  label_counts: readonly Readonly<{ label: string; count: number }>[];
  review_complete: boolean;
}>;

export type WorkspaceState = Readonly<{
  project_id: string;
  account_name: string;
  source_db: string;
  labels: readonly string[];
  active_dataset: Dataset;
  revision: number;
  progress: Readonly<Record<Dataset, Progress>>;
  record: RecordView | null;
  can_previous: boolean;
  can_next: boolean;
  can_undo: boolean;
  save_status: 'saved' | 'recovery_required';
}>;

export type MutationContext = Readonly<{
  project_id: string;
  revision: number;
  dataset: Dataset;
  index: number | null;
}>;

export type ErrorCode =
  | 'INVALID_PATH' | 'INVALID_DATABASE' | 'SCHEMA_MISMATCH' | 'UNSUPPORTED_VALUE'
  | 'EXTRACTION_CONFLICT' | 'SNAPSHOT_MISMATCH' | 'INVALID_LABEL' | 'INVALID_INDEX'
  | 'NO_ACTIVE_PROJECT' | 'STALE_REVISION' | 'INVALID_SESSION' | 'IO_ERROR'
  | 'RECOVERY_REQUIRED' | 'APP_LOCKED' | 'INTERNAL_ERROR';

export type BridgeError = Readonly<{ code: ErrorCode; message: string; retryable: boolean }>;
export type Result<T> = Readonly<{ ok: true; data: T }> | Readonly<{ ok: false; error: BridgeError }>;

export type Counts = Readonly<Record<Dataset, number>>;
export type DatabaseInspection = Readonly<{ account_name: string; counts: Counts; path: string }>;
export type Extraction = Readonly<{ account_name: string; counts: Counts; token: string }>;
export type ProjectSummary = Readonly<{
  project_id: string;
  status: 'available' | 'unavailable';
  account_name: string | null;
  labels: readonly string[] | null;
  updated_at: string | null;
  reason: string | null;
  progress?: Readonly<Record<Dataset, Progress>>;
}>;
export type Theme = 'light' | 'dark';
export type Preferences = Readonly<{ theme: Theme; font_size: number }>;

/** The complete JSON interface exposed by the trusted, local Python host. */
export interface DesktopApi {
  pick_database(): Promise<Result<string | null>>;
  inspect_database(path: string): Promise<Result<DatabaseInspection>>;
  extract_database(path: string, overwrite_confirmed: boolean): Promise<Result<Extraction>>;
  create_project(token: string, labels: readonly string[], initial_dataset: Dataset): Promise<Result<WorkspaceState>>;
  list_projects(): Promise<Result<readonly ProjectSummary[]>>;
  resume_project(project_id: string): Promise<Result<WorkspaceState>>;
  get_state(): Promise<Result<WorkspaceState>>;
  annotate(context: MutationContext, label: string): Promise<Result<WorkspaceState>>;
  skip(context: MutationContext, confirmed: boolean): Promise<Result<WorkspaceState>>;
  navigate(context: MutationContext, direction: 'previous' | 'next'): Promise<Result<WorkspaceState>>;
  jump(context: MutationContext, index: number): Promise<Result<WorkspaceState>>;
  clear_annotation(context: MutationContext): Promise<Result<WorkspaceState>>;
  undo(context: MutationContext): Promise<Result<WorkspaceState>>;
  switch_dataset(context: MutationContext, dataset: Dataset): Promise<Result<WorkspaceState>>;
  save_project(project_id: string): Promise<Result<WorkspaceState>>;
  close_project(project_id: string): Promise<Result<null>>;
  get_preferences(): Promise<Result<Preferences>>;
  set_preferences(theme: Theme, font_size: number): Promise<Result<Preferences>>;
  request_exit(): Promise<Result<null>>;
}

export type Command =
  | { kind: 'new' | 'resume' | 'save' | 'exit' | 'previous' | 'next' | 'skip' | 'jump' | 'clear' | 'undo' | 'shortcuts' | 'about' }
  | { kind: 'label'; label: string }
  | { kind: 'switch'; dataset: Dataset }
  | { kind: 'theme'; theme: Theme }
  | { kind: 'font'; size: number };

export const datasets = ['posts', 'replies'] as const;
export const titles: Readonly<Record<Dataset, string>> = { posts: 'Posts', replies: 'Replies' };
