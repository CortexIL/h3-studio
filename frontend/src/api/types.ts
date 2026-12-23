// Hand-written: the Python routes return plain dicts, so the OpenAPI schema
// has no response models to generate these from. Job and clip timestamps are
// epoch seconds; user timestamps are ISO strings.

export type JobStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
export type Mode = 't2v' | 'i2v' | 'r2v' | 'flf2v' | 'extend' | 'upscale'
export type PodState = 'off' | 'booting' | 'ready' | 'stopping' | 'error'
export type Role = 'user' | 'admin'
export type Policy = 'auto' | 'keep-warm' | 'off'

export interface Me {
  id: string
  email: string
  role: Role
  /** May use the Lab: admins always, others when an admin switches it on. */
  is_developer?: boolean
  avatar_url: string | null
}

export interface Preset {
  width: number
  height: number
  steps: number
  lora: string
  lora_strength: number
  /** The motion / sound-variation values the shortcut was trained at; null = the model's own. */
  shift_video?: number | null
  shift_audio?: number | null
  /** The delivered size, when it differs from the rendered one. 0 = as rendered. */
  output_width?: number
  output_height?: number
  /** Only reachable through an action on a finished clip. */
  hidden?: boolean
}

export interface PublicConfig {
  presets: Record<string, Preset>
  default_preset: string
  default_mode: Mode
  default_seconds: number
  fps: number
  mock: boolean
  /** Where the composer's sound switch starts, for a clip that says nothing. */
  keep_audio: boolean
  /** Render minutes per preset at the 10-second reference length, on the GPU the pod asks for first. */
  estimate: { gpu: string; confidence: 'estimated' | 'measured'; minutes_per_10s: Record<string, number> }
  /** Whether an admin has set up the prompt helper (a language-model key). */
  prompt_helper: boolean
}

/** The prompt helper's answer: the three fields of the model's own format. */
export interface PromptImprove {
  description: string
  sounds: string
  music: string
}

export interface Status {
  /** `ready` and `starting` count the GPUs when more than one can run at once. */
  pod: { state: PodState; detail: string; uptime_s: number; ready?: number; starting?: number }
  counts: Record<JobStatus, number>
  queue: { total_queued: number; total_running: number }
  backend: string
  notice: string
  config: PublicConfig
  user: { email: string; role: Role }
}

export interface Keyframe {
  key: string
  /** Seconds from the start of the clip. */
  at: number
}

export interface Job {
  id: string
  status: JobStatus
  rendering_slot?: number
  prompt: string
  /** What people call the clip ("PERF-025-U01-B"): a batch's `name`, or its picture's filename. Never sent to the model. */
  label: string | null
  ref_images: string[]
  seconds: number
  sequence_done?: number
  sequence_frames?: number[]
  sequence_fixed?: number[]
  sequence_repair?: { state: 'pending' | 'running' | 'applied' | 'failed'; index: number } | null
  sequence_plan?: number[]
  sequence_style?: 'frame' | 'extend' | 'reference'
  sequence_scenes?: string[] | null
  sequence_board?: BoardItem[] | null
  seed: number | null
  mode: Mode
  preset: string
  /** null means the clip made no choice and followed the server's setting. */
  keep_audio: boolean | null
  /** Sound direction: the soundscape and the music, when the clip gave them. */
  sound: string | null
  music: string | null
  /** Render controls on top of the preset. null = the preset's own value. */
  steps: number | null
  shift_video: number | null
  shift_audio: number | null
  width: number | null
  height: number | null
  /** Images pinned at a moment inside the clip. */
  keyframes: Keyframe[]
  /** An audio track the clip follows (an upload key), or null. */
  audio: string | null
  /** References mode: reference videos and standalone audio clips. */
  ref_videos: string[]
  ref_audios: string[]
  /** Effect presets the clip picked, by name. */
  effects: string[]
  /** For an upscale: the clip it enlarges and by how much. */
  source_job_id: string | null
  upscale_factor: number | null
  created_at: number
  started_at: number | null
  finished_at: number | null
  attempts: number
  error: string | null
  bytes: number | null
  queue_position: number | null
  video_url: string | null
  /** The project this clip belongs to, who made it, and what the viewer may do with it. */
  project_id: string
  made_by: string | null
  can_make: boolean
  can_manage: boolean
  poster_url: string | null
}

export interface Clip {
  id: string
  prompt: string
  label: string | null
  ref_images: string[]
  seconds: number
  sequence_done?: number
  sequence_plan?: number[]
  sequence_style?: 'frame' | 'extend' | 'reference'
  sequence_scenes?: string[] | null
  sequence_board?: BoardItem[] | null
  seed: number | null
  preset: string
  mode: Mode
  keep_audio: boolean | null
  /** Sound direction: the soundscape and the music, when the clip gave them. */
  sound: string | null
  music: string | null
  /** Render controls on top of the preset. null = the preset's own value. */
  steps: number | null
  shift_video: number | null
  shift_audio: number | null
  width: number | null
  height: number | null
  /** Images pinned at a moment inside the clip. */
  keyframes: Keyframe[]
  /** An audio track the clip follows (an upload key), or null. */
  audio: string | null
  /** References mode: reference videos and standalone audio clips. */
  ref_videos: string[]
  ref_audios: string[]
  /** Effect presets the clip picked, by name. */
  effects: string[]
  /** For an upscale: the clip it enlarges and by how much. */
  source_job_id: string | null
  upscale_factor: number | null
  created_at: number | null
  finished_at: number | null
  bytes: number | null
  video_url: string | null
  /** The project this clip belongs to, who made it, and what the viewer may do with it. */
  project_id: string
  made_by: string | null
  can_make: boolean
  can_manage: boolean
  poster_url: string | null
}

export interface ArchivePage {
  clips: Clip[]
  next_cursor: string | null
  /** Every clip matching the filters, not just the ones on this page. */
  total: number
}

/** The four totals behind the feed's filters, counted by the server over the
 *  whole feed rather than over the page below - the page has a ceiling. */
export interface JobCounts {
  all: number
  active: number
  ready: number
  failed: number
}

export interface JobsPage {
  jobs: Job[]
  /** Absent from an older server; the feed falls back to counting the page. */
  counts?: JobCounts
  shown?: number
  limit?: number
  has_more?: boolean
}

export interface BoardItem {
  kind: 'generate' | 'image' | 'clip'
  seconds: number
  take: number
  preset: 'sharp' | 'turbo' | 'balanced' | 'final'
  source?: string | null
}

export interface NewJobsBody {
  storyboard?: BoardItem[]
  sequence?: 'minute' | 'preview' | 'custom'
  segment_seconds?: number
  segment_lengths?: number[]
  scenes?: string[]
  continuity?: 'frame' | 'extend' | 'reference'
  prompts: string
  split: 'single' | 'lines'
  seconds?: number
  preset?: string
  mode?: Mode
  count?: number
  seed?: number
  ref_images?: string[]
  keep_audio?: boolean
  sound?: string
  music?: string
  steps?: number
  shift_video?: number
  shift_audio?: number
  width?: number
  height?: number
  keyframes?: Keyframe[]
  audio?: string
  ref_videos?: string[]
  ref_audios?: string[]
  effects?: string[]
}

export interface Estimate {
  preset?: string
  renders?: number
  sequence_plan?: number[]
  visible_frames?: number[]
  board_presets?: Array<string | null>
  continuity?: 'frame' | 'extend' | 'reference'
  seconds?: number
  clips: number
  gpu: string
  rate_per_hour: number
  minutes_per_clip: number
  render_minutes: number
  startup_minutes: number
  /** How many GPUs the batch would run on at once. */
  pods: number
  total_minutes: number
  cost_usd: number
  cost_per_clip_usd: number
  confidence: 'estimated' | 'measured'
}

export interface UploadResult {
  key: string
  name: string
}

export interface BatchResult {
  queued: number
  images: Record<string, string>
  /** Tracks found in a .zip, by their name inside it. */
  audios: Record<string, string>
  missing_images: string[]
}

export interface Usage {
  queued: number
  running: number
  done: number
  failed: number
  cancelled: number
  stored_bytes: number
  last_job_at: number | null
}

export interface AdminUser {
  id: string
  email: string
  role: Role
  is_developer?: boolean
  is_active: boolean
  token_version: number
  created_at: string
  avatar_url: string | null
  usage: Usage
}

/** One rented GPU, as the admin page lists it. */
export interface PodInfo {
  number: number
  state: PodState
  detail: string
  pod_id: string | null
  uptime_s: number
  gpu: string
  rate_per_hour: number
  cost_usd: number
  /** Clips rendering on it right now. */
  rendering: number
}

export interface AdminStatus {
  leader: boolean
  policy: Policy
  /** The experimental faster attention, applied to every clip while on. */
  sage: boolean
  pod: {
    state: PodState
    detail: string
    pod_id: string | null
    uptime_s: number
    gpu: string
    rate_per_hour: number
  }
  pods: PodInfo[]
  /** How many GPUs may run at once, and the most this server allows. */
  max_pods: number
  max_pods_allowed: number
  counts: Record<JobStatus, number>
  inflight: number
  session: { seconds: number; cost_usd: number; limit_usd: number; warn_usd: number }
  backend: string
  error: string
  notice: string
}

export interface Run {
  id: string
  pod_id: string | null
  status: string
  endpoint: string | null
  gpu_type: string | null
  started_at: number | null
  ended_at: number | null
  cost_estimate: number
  note: string | null
}

export interface KeyState {
  present: boolean
  hint: string
}

/** One person, as the "who is on the app" view sees them.
 *
 *  Every duration is seconds and comes from the server. The whole view is about
 *  how long something has been true, and a browser clock a few minutes out
 *  would state the answer confidently and wrongly.
 */
export interface ActivityPerson {
  id: string
  email: string
  role: Role
  is_active: boolean
  created_at: string
  avatar_url: string | null
  /** Served something inside `here_window_s`: a page is open in front of someone. */
  here: boolean
  seen_s_ago: number | null
  /** Since they last changed something rather than just looked at it. */
  acted_s_ago: number | null
  /** The stretch of use they are in now, or the length of their last one. */
  using_for_s: number | null
  queued: number
  running: number
}

export interface AdminActivity {
  people: ActivityPerson[]
  here_count: number
  queued: number
  running: number
  pods_up: number
  pod: AdminStatus['pod']
  session: AdminStatus['session']
  policy: Policy
  /** 'off': nothing is being paid for. 'working': the GPUs have something to do.
   *  'idle': they are up with nothing to do - the case worth catching. */
  verdict: 'off' | 'working' | 'idle'
  /** Since the last clip anywhere stopped rendering. */
  quiet_for_s: number | null
  here_window_s: number
}

export type ProjectRole = 'owner' | 'editor' | 'viewer'

export interface ProjectSummary {
  id: string
  name: string
  my_role: ProjectRole
  members: number
  clips: number
  last_clip_at: number | null
  cover_url: string | null
}

export interface ProjectMember {
  user_id: string
  email: string
  role: ProjectRole
  avatar_url: string | null
  is_me: boolean
}

export interface Project {
  id: string
  name: string
  my_role: ProjectRole
  members: ProjectMember[]
}
