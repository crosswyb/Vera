import {cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react'
import {afterEach,expect,it,vi} from 'vitest'
import {SpeakerCleanup} from '../components/meeting/SpeakerCleanup'
afterEach(()=>cleanup())
it('requires explicit meeting revoke and distinguishes off from physically clean',async()=>{
 let off=false;const api=vi.fn(async(p:string,o?:{method?:string;body?:unknown})=>{if(p.endsWith('/revoke')){off=true;return {state:'cleanup_pending',version:3,authorization:'off',pending_samples:1,pending_readings:0}}
 return {state:off?'off':'can_revoke',version:off?3:2}})
 render(<SpeakerCleanup api={api as never} meetingId="m" current={()=>true}/>)
 expect(api).not.toHaveBeenCalled();fireEvent.click(screen.getByRole('button',{name:'查看本场发言人授权与撤回'}))
 fireEvent.click(await screen.findByRole('button',{name:'撤回本场授权…'}));expect(api.mock.calls.filter(([p])=>p.endsWith('/revoke'))).toHaveLength(0)
 fireEvent.click(screen.getByRole('button',{name:'确认撤回本场既有授权'}))
 expect(await screen.findByText(/本场授权已撤回；仍有受管文件或样本待清理/)).toBeVisible()
 expect(api.mock.calls.find(([p])=>p.endsWith('/revoke'))?.[1]?.body).toEqual({expected_version:2})
 expect(screen.queryByRole('button',{name:'撤回本场授权…'})).toBeNull()
})
it('retry is global, double-confirmed and does not render sample or profile ids',async()=>{
 const api=vi.fn(async(p:string)=>p.endsWith('/retry')?{state:'cleanup_pending'}:
   {state:'cleanup_pending',pending_readings:1,samples:[{id:'private-hidden-id',state:'cleanup_pending'}],profiles:[{id:'hidden-profile'}]})
 render(<SpeakerCleanup api={api as never} current={()=>true}/>)
 fireEvent.click(screen.getByRole('button',{name:'查看本机发言人资料清理状态'}));expect(await screen.findByText(/1 份阅读稿、1 份样本/)).toBeVisible()
 expect(document.body.textContent).not.toContain('private-hidden-id');fireEvent.click(screen.getByRole('button',{name:'重试本机待办…'}))
 fireEvent.click(screen.getByRole('button',{name:'确认重试本机待办'}));await waitFor(()=>expect(api.mock.calls.some(([p])=>p==='/live/v2/speaker-cleanup/retry')).toBe(true))
})
it('checkpoint failure does not enable an operation or attest deletion',async()=>{
 const api=vi.fn(async()=>({state:'cleanup_pending',reason:'checkpoint_unavailable'}))
 render(<SpeakerCleanup api={api as never} current={()=>true}/>)
 fireEvent.click(screen.getByRole('button',{name:'查看本机发言人资料清理状态'}));expect(await screen.findByText(/不要据此认定资料已经移除/)).toBeVisible()
 expect(screen.queryByRole('button',{name:'重试本机待办…'})).toBeNull()
})
it('supports double-confirmed per-profile forget and per-sample revoke without leaking opaque ids',async()=>{
 const pid='11'.repeat(16),sid='22'.repeat(16)
 const calls:string[]=[]
 const api=vi.fn(async(p:string)=>{
  calls.push(p)
  if(p.endsWith('/forget'))return {state:'cleanup_pending',version:2,pending_samples:1}
  if(p.endsWith('/revoke'))return {state:'cleanup_pending',version:2}
  return {state:'available_for_revocation',pending_readings:0,
   profiles:[{id:pid,version:1}],
   samples:[{id:sid,version:1,state:'active'}]}
 })
 render(<SpeakerCleanup api={api as never} current={()=>true}/>)
 fireEvent.click(screen.getByRole('button',{name:'查看本机发言人资料清理状态'}))
 expect(await screen.findByText(/已登记声音档案 #1/)).toBeVisible()
 expect(screen.getByText(/声音样本 #1 · 已保管/)).toBeVisible()
 expect(document.body.textContent).not.toContain(pid)
 expect(document.body.textContent).not.toContain(sid)
 fireEvent.click(screen.getByRole('button',{name:'撤回样本 #1…'}))
 expect(calls.filter(p=>p.endsWith('/revoke'))).toHaveLength(0)
 fireEvent.click(screen.getByRole('button',{name:'确认撤回样本 #1'}))
 expect(await screen.findByText(/已撤回样本 #1/)).toBeVisible()
 expect(api).toHaveBeenCalledWith('/live/v2/speaker-cleanup/samples/'+sid+'/revoke',expect.objectContaining({method:'POST',body:{expected_version:1}}))
 fireEvent.click(screen.getByRole('button',{name:'忘记档案 #1…'}))
 fireEvent.click(screen.getByRole('button',{name:'确认忘记档案 #1'}))
 expect(await screen.findByText(/已停止档案 #1 授权/)).toBeVisible()
 expect(api).toHaveBeenCalledWith('/live/v2/speaker-cleanup/profiles/'+pid+'/forget',expect.objectContaining({method:'POST',body:{expected_version:1}}))
 fireEvent(window,new Event('blur'))
 expect(screen.queryByText(/已登记声音档案 #1/)).toBeNull()
})
