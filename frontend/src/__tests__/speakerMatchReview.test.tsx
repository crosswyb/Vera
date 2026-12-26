import {act,cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react'
import {afterEach,expect,it,vi} from 'vitest'
import {SpeakerMatchCheck} from '../components/meeting/SpeakerMatchCheck'
import {SpeakerEnrollment} from '../components/meeting/SpeakerEnrollment'
import type {LocalApi} from '../components/meeting/LocalMeetingMaterials'
afterEach(()=>{cleanup();vi.useRealTimers()})
const ref={segment_id:'B:confirmed-source',revision:2},task='d'.repeat(32),decision='e'.repeat(64)
const common={meetingId:'B',reference:ref,startMs:4000,endMs:8000,current:()=>true}
const idle={state:'idle',match_version:4},suggest={state:'suggested',reference:ref,task_id:task,decision_version:decision,display_name:'合成午',match_version:4}
const click=(title:string)=>fireEvent.click(screen.getByRole('button',{name:title}))
const start='试比对归档选段（合成验收）'
it('requires a server-authorized scoped candidate after explicit request; rejection is not postponement',async()=>{
  const api=vi.fn().mockResolvedValueOnce(idle).mockResolvedValueOnce({state:'waiting',task_id:task})
    .mockResolvedValueOnce(suggest).mockResolvedValueOnce(suggest)
    .mockResolvedValueOnce({state:'rejected'}).mockResolvedValueOnce({state:'rejected',reference:ref,match_version:4})
  render(<SpeakerMatchCheck {...common} api={api as LocalApi}/>)
  expect(api).not.toHaveBeenCalled();click(start);await screen.findByText('还没有核对这句。')
  click('使用已授权样本核对这句');expect(api).toHaveBeenCalledTimes(1);click('同意，仅比对这个归档区间');await screen.findByText('建议：合成午')
  expect(api.mock.calls[1][1].body).toEqual({reference:ref,expected_match_version:4,confirm_archived_compare:true})
  click('暂不处理');expect(screen.queryByText('建议：合成午')).toBeNull();expect(api).toHaveBeenCalledTimes(3)
  click(start);await screen.findByText('建议：合成午');click('不是此人');await screen.findByText(/已标记不是此人/)
  expect(api.mock.calls[4][1].body).toEqual({task_id:task,decision_version:decision,action:'reject'})
  expect(screen.queryByText('建议：合成午')).toBeNull()
})
it.each([{...suggest,reference:{...ref,revision:1}},{...suggest,state:'unavailable'},{...suggest,decision_version:''}])('discards foreign refs, unauthorized names, or missing decision proofs',async row=>{
  const api=vi.fn().mockResolvedValue(row);render(<SpeakerMatchCheck {...common} api={api as LocalApi}/>);click(start)
  await screen.findByText(/无法核对当前授权或原话版本/)
  expect(screen.queryByText(/合成午/)).toBeNull();expect(screen.queryByRole('button',{name:'确认本句是此人'})).toBeNull()
})
it('withdraws a visible suggestion if the local status read fails and rejects late replies after blur',async()=>{
  vi.useFakeTimers()
  try{
    let resolve!:(v:unknown)=>void
    const api=vi.fn().mockResolvedValueOnce(suggest).mockRejectedValueOnce(Error('denied')).mockImplementationOnce(()=>new Promise(r=>{resolve=r}))
    render(<SpeakerMatchCheck {...common} api={api as LocalApi}/>);click(start)
    await act(async()=>{await vi.advanceTimersByTimeAsync(0)})
    expect(screen.getByText('建议：合成午')).toBeVisible()
    await act(async()=>{await vi.advanceTimersByTimeAsync(700)})
    expect(screen.getByText(/无法核对当前授权或原话版本/)).toBeVisible();expect(screen.queryByText(/合成午/)).toBeNull()
    click('重新核对状态');fireEvent.blur(window);await act(async()=>{resolve(suggest);await Promise.resolve()});expect(screen.queryByText(/合成午/)).toBeNull()
  }finally{vi.useRealTimers()}
})
it('sends a second, explicit purpose only for the selected source and separately selected target',async()=>{
 const api=vi.fn().mockResolvedValueOnce({voice_matching:'not_validated',profiles:[]})
   .mockResolvedValueOnce({targets:[{meeting_id:'B',title:'合成采购会'}]}).mockResolvedValueOnce({voice_matching:'not_validated',results:[{state:'waiting_vault'}]})
 const src={item:{...ref,state:'confirmed' as const,display_name:'合成午',attribution_version:3},text:'合成报名'}
 render(<SpeakerEnrollment api={api as LocalApi} meetingId="A" grant={4} current={()=>true} sources={[src]} matchSelections/>)
 click('另行登记声音样本…');fireEvent.click(await screen.findByLabelText('保留来源：合成报名'))
 fireEvent.change(screen.getByLabelText('保存到'),{target:{value:'new'}})
 fireEvent.change(screen.getByLabelText('本人同意的本地凭据编号'),{target:{value:'local-qaConsent123456'}})
 fireEvent.change(screen.getByLabelText('保管截至'),{target:{value:new Date(Date.now()+86400000).toISOString().slice(0,16)}})
 click('查看可另行授权的会议');const target=await screen.findByLabelText('允许这个样本用于哪场的会后归档核对')
 expect((target as HTMLSelectElement).value).toBe('');fireEvent.change(target,{target:{value:'B'}})
 fireEvent.change(screen.getByLabelText('录音环境'),{target:{value:'room'}})
 click('核对所选保管范围');click('确认所选样本及指定会议权限')
 await waitFor(()=>expect(api).toHaveBeenCalledTimes(3))
 expect(api.mock.calls[2][1].body.entries[0]).toMatchObject({environment:'room',consent:{purposes:['enroll','match_archived'],match_meetings:['B']}})
})
it('withdraws one pending post-meeting request without deciding a person',async()=>{
 const api=vi.fn().mockResolvedValueOnce({state:'waiting',reference:ref,task_id:task,match_version:2})
   .mockResolvedValueOnce({state:'withdrawn'}).mockResolvedValueOnce({state:'withdrawn',reference:ref,match_version:3})
 render(<SpeakerMatchCheck {...common} api={api as LocalApi}/>);click(start);await screen.findByText('等待本机核对。')
 click('撤回这句的会后比对授权');await screen.findByText('已撤回这句的会后比对授权。')
 expect(api.mock.calls[1][0]).toBe('/live/v2/meetings/B/speaker-match/withdraw')
 expect(api.mock.calls[1][1].body).toEqual({task_id:task});expect(screen.queryByText(/建议：/)).toBeNull()
})
