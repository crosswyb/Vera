import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../lib/api'
import type { SpeakerLocalMeetingView, TranscriptSegment } from '../lib/types'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { SpeakerSegmentPopover } from '../components/meeting/SpeakerSegmentControl'
import { TranscriptPane } from '../components/meeting/TranscriptPane'
import { useSpeakerLocalMeeting } from '../components/meeting/useSpeakerLocalMeeting'

afterEach(cleanup)

const segments: TranscriptSegment[] = [
  { segment_id: 's1', revision: 1, type: 'transcript.final', source: 'microphone', text: '合成原话甲', audio_start_ms: 0, audio_end_ms: 5000 },
  { segment_id: 's2', revision: 1, type: 'transcript.final', source: 'system', text: '合成原话乙', audio_start_ms: 5500, audio_end_ms: 9000 },
]

function fixture() {
  const group = {
    group_id: 'g1', group_number: 1, label_display: '声音 1', confirmed: false,
    segment_count: 3, group_state_token: 'group-one',
  }
  const row = {
    group: 'g1', group_number: 1, state: 'anonymous', quality: 'speech', can_enroll: true,
    voiced_ms: 5000, segment_state_token: 'segment-one', group_state_token: group.group_state_token,
  }
  const view: SpeakerLocalMeetingView = {
    feature_enabled: true, enabled: true, match_enabled: true, version: 1,
    can_analyze: true, analysis: { state: 'idle' }, active_profile_count: 0, can_undo: true,
    groups: [group, { ...group, group_id: 'g2', group_number: 2, label_display: '声音 2', group_state_token: 'group-two' }],
    segments: {
      s1: row,
      s2: { ...row, segment_state_token: 'segment-two', voiced_ms: 3500 },
    },
  }
  const onApplyLabel = vi.fn().mockResolvedValue(undefined)
  const onEnrollVoiceprint = vi.fn().mockResolvedValue({ profile_id: 'profile-new' })
  const common = { meetingId: 'synthetic', modelsInstalled: true, onApplyLabel, onEnrollVoiceprint }
  const bar = {
    ...common, view, segments, selectedFilter: 'group:g1' as const, loading: false, isListening: false,
    isImporting: false, onToggleMeetingEnabled: vi.fn(), onFilterChange: vi.fn(), onAnalyze: vi.fn(),
    onOpenSpeakerSettings: vi.fn(), onUndo: vi.fn(), onNamedExport: vi.fn(),
  }
  const popover = {
    ...common, segmentId: 's1', segment: segments[0], info: row, groups: view.groups, profiles: [], onClose: vi.fn(),
  }
  const pane = {
    meeting: { id: 'synthetic', title: '合成会议', state: 'ended' }, effectiveTheme: 'dark' as const,
    segments: [segments[0]], questions: [], hasMoreOlder: false, showingOlderPage: false,
    loadingOlder: false, followLatest: false, focusedSegmentId: null, selectedQuestionId: null, isListening: false,
    onFollowLatestChange: vi.fn(), onLoadOlder: vi.fn(), onReturnToLatest: vi.fn(), onInspectSegment: vi.fn(),
    onSelectQuestion: vi.fn(), onAddUtterance: vi.fn(), onOpenQuestionFromComposer: vi.fn(),
    speakerLocalView: view, speakerModelsInstalled: true, onApplySpeakerLabel: onApplyLabel, onEnrollVoiceprint,
  }
  return { bar, pane, popover, group, row, view, onApplyLabel, onEnrollVoiceprint }
}

const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))

describe('发言人操作范围', () => {
  it('录音尚未封存时可在命名面板一次保存，换人或改期限清除勾选', () => {
    const { popover, onApplyLabel, onEnrollVoiceprint } = fixture()
    render(<SpeakerSegmentPopover {...popover} info={{ ...popover.info, can_enroll: false }} />)
    const checkbox = screen.getByRole('checkbox', { name: /记住声纹/ })
    expect(checkbox).not.toBeChecked()
    fireEvent.click(checkbox)
    fireEvent.change(screen.getByLabelText('发言人称呼'), { target: { value: '合成甲' } })
    expect(checkbox).not.toBeChecked()
    fireEvent.click(checkbox)
    fireEvent.change(screen.getByLabelText(/保管期限/), { target: { value: '90' } })
    expect(checkbox).not.toBeChecked()
    fireEvent.click(checkbox)
    click('保存')
    expect(onApplyLabel).toHaveBeenCalledTimes(1)
    expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'name_segment', segment_id: 's1', display_name: '合成甲',
      expected_segment_token: 'segment-one', remember_days: 90,
    })
    expect(onEnrollVoiceprint).not.toHaveBeenCalled()
  })

  it('本机模型就绪时立即测量首次挂载的标签栏', () => {
    const { bar } = fixture()
    const width = vi.spyOn(Element.prototype, 'scrollWidth', 'get').mockReturnValue(600)
    try {
      const { rerender } = render(<SpeakerLocalBar {...bar} modelsInstalled={false} />)
      expect(screen.queryByTestId('speaker-filter-chips')).toBeNull()
      rerender(<SpeakerLocalBar {...bar} modelsInstalled />)
      expect(screen.getByRole('button', { name: '展开全部（2）' })).toBeVisible()
    } finally {
      width.mockRestore()
    }
  })

  it('窄栏只有六个声音时也能在滚动区外展开，换行后仍可收起', () => {
    const { bar, group, view } = fixture()
    view.groups = Array.from({ length: 6 }, (_, i) => ({
      ...group, group_id: `g${i + 1}`, group_number: i + 1, label_display: `声音 ${i + 1}`,
    }))
    render(<SpeakerLocalBar {...bar} />)
    const chips = screen.getByTestId('speaker-filter-chips')
    let width = 260
    Object.defineProperties(chips, {
      clientWidth: { get: () => width },
      scrollWidth: { get: () => Math.max(width, 520) },
    })
    fireEvent(window, new Event('resize'))
    const expand = screen.getByRole('button', { name: /展开全部.*6/ })
    expect(chips).not.toContainElement(expand)
    fireEvent.click(expand)
    width = 700
    fireEvent(window, new Event('resize'))
    expect(screen.getByRole('button', { name: '收起' })).toHaveAttribute('aria-expanded', 'true')
    click('收起')
    expect(screen.queryByRole('button', { name: /展开全部/ })).toBeNull()
  })

  it.each([
    ['segment', '确认历史标注甲', 'confirm_legacy_segment'],
    ['group', '忽略历史标注乙', 'clear_legacy_segment'],
    ['group', '确认历史标注乙', 'confirm_legacy_segment'],
    ['segment', '忽略历史标注甲', 'clear_legacy_segment'],
    ['tentative', '确认同组新增为乙', 'confirm_tentative_segment'],
  ] as const)('行内 %s 复核「%s」只提交所见单句', async (scope, button, action) => {
    const { pane, view, row, group, onApplyLabel } = fixture()
    view.groups[0] = { ...group, legacy_review_name: '乙', legacy_review_count: 1 }
    view.segments.s1 = scope === 'tentative'
      ? { ...row, state: 'tentative_group', tentative_display_name: '乙' }
      : { ...row, state: 'legacy_review', legacy_review_scope: scope, legacy_review_name: scope === 'group' ? '乙' : '甲' }
    render(<TranscriptPane {...pane} />)
    click(button)
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledTimes(1))
    expect(onApplyLabel).toHaveBeenCalledWith({ action, segment_id: 's1', expected_segment_token: 'segment-one' })
  })

  it('整组忽略只清除继承的历史标注', () => {
    const { bar, view, group, onApplyLabel } = fixture()
    view.groups[0] = { ...group, legacy_review_name: '乙', legacy_review_count: 2 }
    render(<SpeakerLocalBar {...bar} />)
    fireEvent.click(screen.getByRole('button', { name: '忽略整组历史标注乙' }))
    expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'clear_legacy_group', group_id: 'g1', expected_group_token: 'group-one',
    })
  })

  it('最后一个继承成员复核后隐藏历史组提示', () => {
    const { bar, view, group } = fixture()
    view.groups[0] = { ...group, legacy_review_name: '历史姓名', legacy_review_count: 0 }
    render(<SpeakerLocalBar {...bar} />)
    expect(screen.queryByText(/历史待复核/)).toBeNull()
    expect(screen.queryByRole('button', { name: '确认复核' })).toBeNull()
  })

  it.each([3, 4])('编辑中由 3 句更新为 %i 句时保留草稿，回车不接受范围变动', async count => {
    const { bar, view, group, onApplyLabel } = fixture()
    const { rerender } = render(<SpeakerLocalBar {...bar} />)
    click('命名此声音')
    const input = screen.getByPlaceholderText(/输入发言人称呼/)
    fireEvent.change(input, { target: { value: '合成甲' } })
    const latest = { ...group, segment_count: count, group_state_token: 'changed-group' }
    rerender(<SpeakerLocalBar {...bar} view={{ ...view, groups: [latest] }} />)
    expect(input).toHaveValue('合成甲')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onApplyLabel).not.toHaveBeenCalled()
    expect(screen.getByText(new RegExp('原 3 句.*现 ' + count + ' 句'))).toBeVisible()
    click('按最新 ' + count + ' 句保存')
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'name_group', group_id: 'g1', display_name: '合成甲', expected_group_token: 'changed-group',
    }))
  })

  it('未分类原话优先使用初始令牌，缺失时提示刷新并阻断提交', async () => {
    const { popover, onApplyLabel, row } = fixture()
    const info = { ...row, group: null, group_number: null, state: 'unresolved', group_state_token: undefined }
    const { rerender } = render(<SpeakerSegmentPopover {...popover} info={{ ...info, segment_state_token: undefined }} />)
    const input = screen.getByLabelText('发言人称呼')
    fireEvent.change(input, { target: { value: '合成乙' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onApplyLabel).not.toHaveBeenCalled()
    expect(screen.getByText(/请刷新/)).toBeVisible()
    rerender(<SpeakerSegmentPopover {...popover} info={info} />)
    click(/按最新.*保存/)
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'name_segment', segment_id: 's1', expected_segment_token: 'segment-one', display_name: '合成乙',
    }))
  })

  it('改录音区间和修订号后保留行内草稿，清除动作也须复核范围', async () => {
    const { pane, view, row, onApplyLabel } = fixture()
    const confirmed = { ...row, state: 'confirmed', display_name: '合成原名' }
    view.segments.s1 = confirmed
    const { rerender } = render(<TranscriptPane {...pane} />)
    click('合成原名')
    fireEvent.change(screen.getByLabelText('发言人称呼'), { target: { value: '新草稿' } })
    const updated = { ...confirmed, segment_state_token: 'new-segment' }
    rerender(<TranscriptPane {...pane} segments={[{ ...segments[0], revision: 2, audio_start_ms: 5500, audio_end_ms: 10500 }]}
      speakerLocalView={{ ...view, segments: { s1: updated } }} />)
    const input = screen.getByLabelText('发言人称呼')
    expect(input).toHaveValue('新草稿')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onApplyLabel).not.toHaveBeenCalled()
    click(/按最新.*清除/)
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'clear_segment', segment_id: 's1', expected_segment_token: 'new-segment',
    }))
  })

  it('合并时复核目标组同数量变化，提交源组和目标组的准确版本', async () => {
    const { popover, group, view, onApplyLabel } = fixture()
    const { rerender } = render(<SpeakerSegmentPopover {...popover} />)
    fireEvent.change(screen.getByLabelText('合并到其他声音组'), { target: { value: 'g2' } })
    const changed = { ...view.groups[1], group_state_token: 'changed-target' }
    rerender(<SpeakerSegmentPopover {...popover} groups={[group, changed]} />)
    expect(screen.getByText(/目标组.*已更新/)).toBeVisible()
    expect(screen.queryByRole('button', { name: '合并' })).toBeNull()
    click(/按最新.*合并/)
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledWith({
      action: 'merge_groups', group_id: 'g1', target_group_id: 'g2',
      expected_group_token: 'group-one', expected_target_group_token: 'changed-target',
    }))
  })

  it('合并目标消失后终止操作，旧目标恢复也不会自动选中', () => {
    const { popover, group } = fixture()
    const { rerender } = render(<SpeakerSegmentPopover {...popover} />)
    fireEvent.change(screen.getByLabelText('合并到其他声音组'), { target: { value: 'g2' } })
    rerender(<SpeakerSegmentPopover {...popover} groups={[group]} />)
    rerender(<SpeakerSegmentPopover {...popover} />)
    expect(screen.getByLabelText('合并到其他声音组')).toHaveValue('')
  })
})

describe('声纹与同步标注各自授权', () => {
  it('切换实际样本或同句换段后取消勾选，准确发送所选样本与组的版本', async () => {
    const { bar, view, group, onEnrollVoiceprint } = fixture()
    const { rerender } = render(<SpeakerLocalBar {...bar} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByPlaceholderText(/声纹档案称呼/), { target: { value: '合成甲' } })
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    fireEvent.change(screen.getByLabelText('选择采样原话'), { target: { value: 's2' } })
    expect(screen.getAllByRole('checkbox')[0]).not.toBeChecked()
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toHaveTextContent(/电脑声音.*合成原话乙/)
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    const changed = { ...view.segments.s2, segment_state_token: 'recut-two', group_state_token: 'changed-group' }
    rerender(<SpeakerLocalBar {...bar} view={{ ...view, groups: [{ ...group, group_state_token: 'changed-group' }],
      segments: { ...view.segments, s2: changed } }} />)
    expect(screen.getAllByRole('checkbox')[0]).not.toBeChecked()
    expect(screen.getByPlaceholderText(/声纹档案称呼/)).toHaveValue('合成甲')
    expect(onEnrollVoiceprint).not.toHaveBeenCalled()
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    click(/按最新.*保存.*声纹/)
    await waitFor(() => expect(onEnrollVoiceprint).toHaveBeenCalledWith({
      meeting_id: 'synthetic', segment_id: 's2', expected_segment_token: 'recut-two',
      group_id: 'g1', expected_group_token: 'changed-group', expiry_days: 180, display_name: '合成甲', consent_confirmed: true,
    }))
  })

  it('异步登记期间新增成员也只按原组联动，失败后仅在明确接受最新范围时重试标注', async () => {
    const { bar, view, group, onEnrollVoiceprint, onApplyLabel } = fixture()
    let resolve!: (value: { profile_id: string }) => void
    onEnrollVoiceprint.mockImplementation(() => new Promise(done => { resolve = done }))
    onApplyLabel.mockRejectedValueOnce(new ApiError('分组已更新', 409))
    const { rerender } = render(<SpeakerLocalBar {...bar} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByPlaceholderText(/声纹档案称呼/), { target: { value: '合成甲' } })
    screen.getAllByRole('checkbox').forEach(cb => fireEvent.click(cb))
    click('保存本机声纹')
    rerender(<SpeakerLocalBar {...bar} view={{ ...view, groups: [{ ...group, segment_count: 4, group_state_token: 'group-four' }] }} />)
    await act(async () => resolve({ profile_id: 'new-profile' }))
    const label = { action: 'name_group', group_id: 'g1', display_name: '合成甲', profile_id: 'new-profile' }
    expect(onApplyLabel).toHaveBeenCalledWith({ ...label, expected_group_token: 'group-one' })
    expect(screen.queryByRole('button', { name: '保存本机声纹' })).toBeNull()
    click(/按最新 4 句重试标注/)
    await waitFor(() => expect(onApplyLabel).toHaveBeenCalledWith({ ...label, expected_group_token: 'group-four' }))
    expect(onEnrollVoiceprint).toHaveBeenCalledTimes(1)
  })

  it('单句登记待返回时切换会议，晚到的结果不得再触发命名', async () => {
    const { popover, onEnrollVoiceprint, onApplyLabel } = fixture()
    let resolve!: (value: { profile_id: string }) => void
    onEnrollVoiceprint.mockImplementation(() => new Promise(done => { resolve = done }))
    const { rerender } = render(<SpeakerSegmentPopover {...popover} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByLabelText('声纹档案称呼'), { target: { value: '合成乙' } })
    screen.getAllByRole('checkbox').forEach(cb => fireEvent.click(cb))
    click('保存本机声纹')
    rerender(<SpeakerSegmentPopover {...popover} meetingId="another" />)
    await act(async () => resolve({ profile_id: 'new-profile' }))
    expect(onApplyLabel).not.toHaveBeenCalled()
  })

  it('登记后单句换段时同时保留登记依据与新原话，重试仅命名最新单句', async () => {
    const { popover, row, onEnrollVoiceprint, onApplyLabel } = fixture()
    onApplyLabel.mockRejectedValueOnce(new ApiError('原话已更新', 409))
    const { rerender } = render(<SpeakerSegmentPopover {...popover} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByLabelText('声纹档案称呼'), { target: { value: '合成乙' } })
    screen.getAllByRole('checkbox').forEach(cb => fireEvent.click(cb))
    click('保存本机声纹')
    await screen.findByRole('button', { name: '重试标注本场' })
    rerender(<SpeakerSegmentPopover {...popover} info={{ ...row, segment_state_token: 'new-cut' }}
      segment={{ ...segments[0], text: '换段后原话', audio_start_ms: 5500, audio_end_ms: 10500 }} />)
    expect(screen.getByText('合成原话甲')).toBeVisible()
    expect(screen.getByText('换段后原话')).toBeVisible()
    click('按最新 1 句重试标注')
    await waitFor(() => expect(onApplyLabel).toHaveBeenLastCalledWith({
      action: 'name_segment', segment_id: 's1', expected_segment_token: 'new-cut',
      display_name: '合成乙', profile_id: 'profile-new',
    }))
    expect(onEnrollVoiceprint).toHaveBeenCalledTimes(1)
  })

  it('登记中的原话离开声音组时终止联动，不以其他样本替代', async () => {
    const { bar, view, onEnrollVoiceprint, onApplyLabel } = fixture()
    let resolve!: (value: { profile_id: string }) => void
    onEnrollVoiceprint.mockImplementation(() => new Promise(done => { resolve = done }))
    const { rerender } = render(<SpeakerLocalBar {...bar} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByLabelText('声纹档案称呼'), { target: { value: '合成甲' } })
    screen.getAllByRole('checkbox').forEach(cb => fireEvent.click(cb))
    click('保存本机声纹')
    rerender(<SpeakerLocalBar {...bar} view={{ ...view, segments: { s2: view.segments.s2 } }} />)
    rerender(<SpeakerLocalBar {...bar} />)
    await act(async () => resolve({ profile_id: 'new-profile' }))
    expect(onApplyLabel).not.toHaveBeenCalled()
    expect(onEnrollVoiceprint).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: '保存本机声纹' })).toBeNull()
  })

  it('更长的发言到达不替换已选样本，同意后只能按明确提示的范围登记', async () => {
    const { bar, view, group, onEnrollVoiceprint } = fixture()
    const { rerender } = render(<SpeakerLocalBar {...bar} />)
    click('记住TA的声纹')
    fireEvent.change(screen.getByLabelText('声纹档案称呼'), { target: { value: '合成甲' } })
    fireEvent.click(screen.getAllByRole('checkbox')[0])
    const newer = { ...view.segments.s2, voiced_ms: 8000, segment_state_token: 'newer-two' }
    rerender(<SpeakerLocalBar {...bar} view={{
      ...view, groups: [{ ...group, group_state_token: 'group-revised' }], segments: { ...view.segments, s2: newer },
    }} />)
    expect(screen.getByLabelText('选择采样原话')).toHaveValue('s1')
    expect(screen.getByTestId('speaker-bar-enroll-preview')).toHaveTextContent('合成原话甲')
    click(/按最新 3 句范围保存声纹/)
    await waitFor(() => expect(onEnrollVoiceprint).toHaveBeenCalledWith(expect.objectContaining({
      segment_id: 's1', expected_segment_token: 'segment-one', expected_group_token: 'group-revised',
    })))
  })
})

describe('整场历史授权', () => {
  it('无需补算授权时分析只发普通请求，不能复用其他时段的授权', async () => {
    const { bar, view } = fixture()
    const current = { ...view, history_consent_required: false, consent_token: 'first-generation' }
    const api = vi.fn(async (path: string, _options?: unknown) => path.endsWith('/profiles') ? { profiles: [] } : current)
    const { result } = renderHook(() => useSpeakerLocalMeeting({
      api: api as never, meetingId: bar.meetingId, enabledByContext: true, featureEnabledHint: true,
      meetingState: 'ended', isListening: false, isImporting: false, lastFinalSegmentKey: '',
    }))
    await waitFor(() => expect(result.current.view).toBeTruthy())
    await expect(result.current.triggerAnalyze('first-generation')).rejects.toThrow(/授权范围已更新/)
    await act(async () => result.current.triggerAnalyze())
    expect(api.mock.calls.filter(([path]) => path.endsWith('/analyze'))).toEqual([
      ['/live/v2/meetings/synthetic/speaker-local/analyze', { method: 'POST', body: {} }],
    ])
  })

  it('未开启时禁止分析。开启后可取消，只有主动同意才发送当前授权版本', async () => {
    const { bar, view } = fixture()
    const historical = { ...view, history_consent_required: true, consent_token: 'first-generation' }
    const api = vi.fn(async (path: string, _options?: unknown) => path.endsWith('/profiles') ? { profiles: [] } : historical)
    const { result } = renderHook(() => useSpeakerLocalMeeting({
      api: api as never, meetingId: bar.meetingId, enabledByContext: true, featureEnabledHint: true,
      meetingState: 'ended', isListening: false, isImporting: false, lastFinalSegmentKey: '',
    }))
    await waitFor(() => expect(result.current.view).toBeTruthy())
    const props = { ...bar, onAnalyze: result.current.triggerAnalyze }
    const { rerender } = render(<SpeakerLocalBar {...props} view={{ ...historical, enabled: false }} />)
    expect(screen.queryByRole('button', { name: '发言人操作菜单' })).toBeNull()
    expect(screen.queryByRole('button', { name: '重新分析发言人' })).toBeNull()
    rerender(<SpeakerLocalBar {...props} view={historical} />)
    click('发言人操作菜单')
    click('重新分析发言人')
    expect(screen.getByText(/整场录音.*关闭/)).toBeVisible()
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(screen.getByRole('button', { name: '确认分析整场录音' })).toBeDisabled()
    click('取消')
    expect(api.mock.calls.filter(([path]) => path.endsWith('/analyze'))).toHaveLength(0)
    click('发言人操作菜单')
    click('重新分析发言人')
    fireEvent.click(screen.getByRole('checkbox'))
    click('确认分析整场录音')
    await waitFor(() => expect(api).toHaveBeenCalledWith('/live/v2/meetings/synthetic/speaker-local/analyze',
      { method: 'POST', body: { include_history: true, expected_consent_token: 'first-generation' } }))
  })

  it('授权范围变动后不复用旧勾选，缺少版本时不补算', () => {
    const { bar, view } = fixture()
    const initial = { ...view, history_consent_required: true, consent_token: 'first-generation' }
    const { rerender } = render(<SpeakerLocalBar {...bar} view={initial} />)
    click('发言人操作菜单')
    click('重新分析发言人')
    fireEvent.click(screen.getByRole('checkbox'))
    rerender(<SpeakerLocalBar {...bar} view={{ ...initial, consent_token: 'next-generation' }} />)
    expect(screen.queryByRole('checkbox', { checked: true })).toBeNull()
    rerender(<SpeakerLocalBar {...bar} view={{ ...initial, consent_token: undefined }} />)
    expect(screen.queryByRole('button', { name: '确认分析整场录音' })).toBeNull()
    expect(bar.onAnalyze).not.toHaveBeenCalled()
  })

  it('会中单句改人不受同组新句干扰，暂存合并时仍提示源组变化', async () => {
    const { popover, group, view, row, onApplyLabel } = fixture()
    const tentativeRow = {
      ...row,
      state: 'tentative_group',
      tentative_display_name: '合成张工',
    }
    const { rerender } = render(
      <SpeakerSegmentPopover
        {...popover}
        info={tentativeRow}
        groups={[{ ...group, label_display: '合成张工', has_group_label: true, tentative_count: 2 }, view.groups[1]]}
      />,
    )
    expect(screen.queryByText(/本句当前按同组自动跟随/)).toBeNull()
    expect(screen.getByRole('radio', { name: '仅此句' })).toBeChecked()
    const input = screen.getByLabelText('发言人称呼')
    fireEvent.change(input, { target: { value: '合成赵工' } })

    // Another utterance arrives in the same group (group token & count change, segment token unchanged).
    const updatedGroup = { ...group, label_display: '合成张工', has_group_label: true, segment_count: 4, tentative_count: 3, group_state_token: 'group-next' }
    rerender(<SpeakerSegmentPopover {...popover} info={tentativeRow} groups={[updatedGroup, view.groups[1]]} />)
    expect(screen.queryByText(/本组.*已更新/)).toBeNull()

    // Staging a merge target immediately reveals the source-group change notice.
    fireEvent.change(screen.getByLabelText('合并到其他声音组'), { target: { value: 'g2' } })
    expect(screen.getByText(/本组「合成张工」已更新/)).toBeVisible()
    fireEvent.change(screen.getByLabelText('合并到其他声音组'), { target: { value: '' } })
    expect(screen.queryByText(/本组「合成张工」已更新/)).toBeNull()

    // Single-segment Enter submit still works cleanly without stale-group blocking.
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() =>
      expect(onApplyLabel).toHaveBeenCalledWith({
        action: 'name_segment',
        segment_id: 's1',
        expected_segment_token: 'segment-one',
        display_name: '合成赵工',
      }),
    )
  })
})
