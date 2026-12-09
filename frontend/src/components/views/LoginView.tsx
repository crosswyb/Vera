import React, { useState } from 'react'
import { AudioWaveform } from 'lucide-react'

export function LoginView({
  error,
  loading,
  onSubmit,
}: {
  error: string
  loading: boolean
  onSubmit: (code: string) => Promise<void>
}) {
  const [code, setCode] = useState('')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!code.trim() || loading) return
    await onSubmit(code.trim())
  }

  return (
    <main className="h-full flex items-center justify-center bg-[var(--canvas)] px-6">
      <section
        id="login"
        aria-labelledby="login-heading"
        className="w-full max-w-[380px] rounded-[18px] border border-[var(--border)] bg-[var(--raised)] p-7 shadow-[0_18px_48px_rgba(15,23,42,0.14)] space-y-5"
      >
        <div className="space-y-2 text-center">
          <span className="mx-auto w-11 h-11 rounded-2xl bg-[var(--accent-soft)] text-[var(--accent)] flex items-center justify-center">
            <AudioWaveform className="w-5 h-5" />
          </span>
          <h1 id="login-heading" className="text-[20px] font-semibold text-[var(--text)]">
            真实交互
          </h1>
          <p className="text-[13px] text-[var(--muted)]">会议中的问题，会后有据可查。</p>
        </div>

        <form id="login-form" onSubmit={handleSubmit} className="space-y-3.5">
          <div className="space-y-1.5">
            <label htmlFor="access-code" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
              工作区访问码
            </label>
            <input
              id="access-code"
              type="password"
              value={code}
              required
              autoComplete="off"
              aria-label="工作区访问码"
              placeholder="输入访问码…"
              onChange={(e: React.ChangeEvent<HTMLInputElement>) => setCode(e.target.value)}
              className="mac-field"
            />
          </div>

          {error && (
            <p id="login-error" role="alert" className="text-[12.5px] text-[var(--danger)]">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={loading || !code.trim()}
            className="mac-btn-primary w-full !h-[36px]"
          >
            {loading ? '正在验证…' : '进入工作区'}
          </button>
        </form>

        <p className="text-center text-[12px] text-[var(--muted)]">
          桌面 App 会自动进入本机工作区。
        </p>
      </section>
    </main>
  )
}
