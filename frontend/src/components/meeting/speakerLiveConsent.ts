import type {LocalApi} from './LocalMeetingMaterials'
export type NewSpeakerMode='off'|'groups'|'live'
export const liveMinutes=5
// No implicit fallback to a real audio device, old meeting grant, archive permission or enrollment.
// A choice of "groups + live" expressly consents to both. Losing the second does not undo the first.
export async function registerNewSpeakerConsent(api:LocalApi,mid:string,mode:NewSpeakerMode,current:()=>boolean){
  if(mode==='off'||!current())return ''
  const base='/live/v2/meetings/'+encodeURIComponent(mid)+'/'
  let grouped=false
  try{
    const group=await api<{state:string;authorization_version:number}>(base+'speaker-attribution/permissions',{method:'POST',fresh:true,isCurrent:current,body:{enabled:true,expected_version:0}})
    if(!current())return ''
    if(group.state!=='meeting_only'||group.authorization_version!==1)throw Error()
    grouped=true
    if(mode==='groups')return '已登记仅本场匿名分组，不比对声音库。'
    const live=await api<{state:string;use_version:number}>(base+'speaker-live-match/permission',{method:'POST',fresh:true,isCurrent:current,body:{
      expected_version:0,source:'microphone',mode:'live_match',confirmed_live:true,expires_at:Math.floor(Date.now()/1000)+liveMinutes*60}})
    if(!current())return ''
    if(live.state!=='live_match'||!Number.isSafeInteger(live.use_version)||live.use_version<=0)throw Error()
    return '已登记本场实时比对授权，还没有开始内置数字输入；不授权会后补算。'
  }catch{return !current()?'':grouped?'已登记本场分组；尚不能确认实时比对已获准，请查看本场授权。':'会议已建；尚不能确认发言人授权，请查看本场状态。'}
}
