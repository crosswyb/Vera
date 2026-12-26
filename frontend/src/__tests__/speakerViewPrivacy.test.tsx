import {act,cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react'
import {afterEach,expect,it,vi} from 'vitest'
import {VeraChatView} from '../components/views/VeraChatView'
import {SpeakerViewFence} from '../components/meeting/SpeakerViewFence'
import {statusPath} from '../lib/speakerViewLease'
import type {AskTurn} from '../lib/types'
afterEach(()=>cleanup())
const a='a'.repeat(64),b='b'.repeat(64)
const props={meetings:[],onNotify:vi.fn(),onOpenSettingsAI:vi.fn(),onOpenTranscriptSource:vi.fn(),
  onOpenSummaryRevision:vi.fn(),onOpenAnswerFeedback:vi.fn()}
function fixture(){
  const saved:AskTurn[]=[]
  let stamp=a,failHistory=false,offline=false,delay=0
  const sid='s'.repeat(32), quoted='合成甲：不要广播这句原话。'
  const api=vi.fn(async(path:string,opts?:{body?:unknown})=>{
    if(path===statusPath){if(offline)throw Error('offline');return {available:true,stamp}}
    if(path==='/live/v2/ask/models')return {profiles:[]}
    if(path==='/live/v2/ask/sessions')return {sessions:[{session_id:sid,title:'合成会话'}]}
    if(path.endsWith('/session/'+sid)){if(failHistory)throw Error('denied');return {session_id:sid,meeting_id:null,turns:saved.slice()}}
    if(path==='/live/v2/ask/session')return {session_id:sid}
    if(path==='/live/v2/ask'){
      if(delay)await new Promise(r=>setTimeout(r,delay))
      saved.push({turn_id:'t',question:'本机人物原话（未联网）',status:'local',answer:'历史仅保留占位'})
      return {turn_id:'t',private_speaker_read:true,speaker_view_stamp:stamp,status:'local',answer:quoted}
    }
    throw Error('unexpected '+path+' '+Boolean(opts))
  })
  return {api,quoted,set:(o:{stamp?:string;failHistory?:boolean;offline?:boolean;delay?:number})=>{
    if(o.stamp)stamp=o.stamp;if(o.failHistory!==undefined)failHistory=o.failHistory;if(o.offline!==undefined)offline=o.offline;if(o.delay!==undefined)delay=o.delay
  }}
}
async function send(){const input=await screen.findByLabelText('向 Vera 提问');fireEvent.change(input,{target:{value:'合成甲说了什么？'}})
  fireEvent.click(screen.getByRole('button',{name:'发送'}))}
it('keeps the live private answer over a redacted history turn, discards it after revocation and never restores old plaintext',async()=>{
  vi.useFakeTimers({shouldAdvanceTime:true})
  try{
    const t=fixture();render(<VeraChatView api={t.api as never} {...props}/>);await send()
    expect(await screen.findByText(t.quoted)).toBeVisible();expect(screen.queryByText('历史仅保留占位')).toBeNull()
    const started=performance.now();t.set({stamp:b})
    await act(async()=>{await vi.advanceTimersByTimeAsync(700)})
    await waitFor(()=>expect(screen.queryByText(t.quoted)).toBeNull(),{timeout:1800});expect(performance.now()-started).toBeLessThan(1800)
    expect(screen.queryByText('合成甲说了什么？')).toBeNull()
    t.set({stamp:a});await act(async()=>{await vi.advanceTimersByTimeAsync(750)})
    expect(screen.queryByText(t.quoted)).toBeNull()
    expect(t.api.mock.calls.filter(([p])=>p===statusPath).every(([,opts])=>!opts?.body)).toBe(true)
  }finally{vi.useRealTimers()}
})
it('forgets the question and private result when the generic history fails or the response arrives after blur',async()=>{
  vi.useFakeTimers({shouldAdvanceTime:true})
  try{
    const t=fixture();render(<VeraChatView api={t.api as never} {...props}/>);await screen.findByLabelText('向 Vera 提问')
    t.set({failHistory:true});await send()
    await waitFor(()=>expect(t.api.mock.calls.filter(([p])=>p==='/live/v2/ask').length).toBe(1))
    await screen.findByText('本机私密内容未保存在通用历史，请在当前授权下重新核对。')
    expect(screen.queryByText(t.quoted)).toBeNull()
    t.set({failHistory:false,delay:100});await send()
    await waitFor(()=>expect(t.api.mock.calls.filter(([p])=>p==='/live/v2/ask').length).toBe(2))
    fireEvent(window,new Event('blur'));await act(async()=>{await vi.advanceTimersByTimeAsync(180)})
    expect(screen.queryByText(t.quoted)).toBeNull();expect(screen.queryByText('合成甲说了什么？')).toBeNull()
  }finally{vi.useRealTimers()}
})
it('shares a single status check across open views, drops both on disconnection before two seconds',async()=>{
  vi.useFakeTimers({shouldAdvanceTime:true})
  try{
    const t=fixture()
    render(<><SpeakerViewFence api={t.api as never}><p>语句甲</p></SpeakerViewFence>
      <SpeakerViewFence api={t.api as never}><p>语句乙</p></SpeakerViewFence></>)
    expect(await screen.findByText('语句甲')).toBeVisible();expect(screen.getByText('语句乙')).toBeVisible()
    expect(t.api.mock.calls.filter(([p])=>p===statusPath)).toHaveLength(1)
    t.set({offline:true});const t0=performance.now()
    await act(async()=>{await vi.advanceTimersByTimeAsync(700)})
    await waitFor(()=>expect(screen.queryByText('语句甲')).toBeNull(),{timeout:1800})
    expect(screen.queryByText('语句乙')).toBeNull();expect(performance.now()-t0).toBeLessThan(1800)
  }finally{vi.useRealTimers()}
})
