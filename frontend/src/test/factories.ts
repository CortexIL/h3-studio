import type { Job, Project, ProjectSummary, Status } from '@/api/types'

let n = 0

export function makeJob(overrides: Partial<Job> = {}): Job {
  n += 1
  const id = overrides.id ?? `job-${n}`
  return {
    id,
    status: 'queued',
    prompt: `Prompt ${n}`,
    label: null,
    ref_images: [],
    seconds: 10,
    seed: null,
    mode: 'i2v',
    preset: 'final',
    keep_audio: null,
    sound: null,
    music: null,
    steps: null,
    shift_video: null,
    shift_audio: null,
    width: null,
    height: null,
    keyframes: [],
    audio: null,
    ref_videos: [],
    ref_audios: [],
    source_job_id: null,
    upscale_factor: null,
    effects: [],
    created_at: 1_700_000_000 + n,
    started_at: null,
    finished_at: null,
    attempts: 0,
    error: null,
    bytes: null,
    queue_position: null,
    video_url: null,
    poster_url: null,
    project_id: 'p-1',
    made_by: null,
    can_make: true,
    can_manage: true,
    ...overrides,
  }
}

export function makeStatus(overrides: Partial<Status> = {}): Status {
  return {
    pod: { state: 'off', detail: 'The GPU starts when there is something to render.', uptime_s: 0 },
    counts: { queued: 0, running: 0, done: 0, failed: 0, cancelled: 0 },
    queue: { total_queued: 0, total_running: 0 },
    backend: 'mock',
    notice: '',
    config: {
      presets: {
        draft: { width: 768, height: 432, steps: 20, lora: '', lora_strength: 1, hidden: true },
        final: { width: 1344, height: 768, steps: 30, lora: '', lora_strength: 1 },
        turbo: { width: 1344, height: 768, steps: 4, lora: 'turbo.safetensors', lora_strength: 1 },
        balanced: { width: 1344, height: 768, steps: 8, lora: 'turbo8.safetensors', lora_strength: 1 },
        sharp: { width: 1344, height: 768, steps: 6, lora: 'sharp.safetensors', lora_strength: 0.9, shift_video: 8, shift_audio: 3 },
        sharp_plus: { width: 1344, height: 768, steps: 6, lora: 'sharp.safetensors', lora_strength: 0.9, shift_video: 8, shift_audio: 3 },
        hd720: { width: 1344, height: 768, steps: 30, lora: '', lora_strength: 1, output_width: 1280, output_height: 720, hidden: true },
      },
      default_preset: 'turbo',
      default_mode: 'i2v',
      default_seconds: 10,
      fps: 24,
      mock: true,
      keep_audio: true,
      estimate: { gpu: 'NVIDIA L40', confidence: 'estimated', minutes_per_10s: { draft: 4.8, final: 65, turbo: 8.7, balanced: 17.4, sharp: 13, sharp_plus: 13, hd720: 65 } },
      prompt_helper: false,
    },
    user: { email: 'a@h3.local', role: 'user' },
    ...overrides,
  }
}

export function makeProject(overrides: Partial<Project> = {}): Project {
  return {
    id: 'p-1',
    name: 'School film',
    my_role: 'owner',
    members: [{ user_id: 'u-me', email: 'me@h3.local', role: 'owner', avatar_url: null, is_me: true }],
    ...overrides,
  }
}

export function makeProjectSummary(overrides: Partial<ProjectSummary> = {}): ProjectSummary {
  return {
    id: 'p-1',
    name: 'School film',
    my_role: 'owner',
    members: 1,
    clips: 0,
    last_clip_at: null,
    cover_url: null,
    ...overrides,
  }
}
