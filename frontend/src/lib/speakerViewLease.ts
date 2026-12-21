import {useEffect,useMemo,useSyncExternalStore} from 'react'
import type {ApiRequestOptions} from './api'

type Api=<T>(url:string,opts?:ApiRequestOptions)=>Promise<T>
export const statusPath='/live/v2/speaker-privacy-status'
export const validStamp=(s:unknown):s is string=>typeof s==='string'&&/^[0-9a-f]{64}$/.test(s)
const pulses='vera-local-speaker-status-changed'
const channelName='vera-speaker-status-pulse-v1'
const LIMIT=1500, POLL=650, NETWORK=700
type State={stamp:string|null;generation:number}
const EMPTY:State={stamp:null,generation:0}
const caches=new WeakMap<Api,Fence>()
let channel:BroadcastChannel|null=null,consumers=0
function openPulse(){
  if(consumers++||typeof BroadcastChannel==='undefined')return
  try{channel=new BroadcastChannel(channelName);channel.onmessage=()=>window.dispatchEvent(new Event(pulses))}catch{channel=null}
}
function closePulse(){if(--consumers===0){channel?.close();channel=null}}
export function notifyLocalSpeakerChange(){
  window.dispatchEvent(new Event(pulses));try{channel?.postMessage(null)}catch{/* Cross-context signal is optional; bounded checks still run. */}
}
export class Fence{
  private snapshot:State=EMPTY;private expires=0;private paused=false
  private listeners=new Set<()=>void>();private expiry=0;private interval=0
  private inFlight:{c:AbortController;id:number}|null=null;private cycle=0;private last=0
  constructor(private api:Api){}
  get=()=>this.snapshot
  valid=(s:string)=>!!s&&this.snapshot.stamp===s&&performance.now()<this.expires&&!document.hidden&&!this.paused
  private publish(stamp:string|null){
    if(this.snapshot.stamp===stamp)return
    this.snapshot={stamp,generation:this.snapshot.generation+1};for(const listener of this.listeners)listener()
  }
  private expire=()=>{this.expires=0;this.publish(null)}
  private cancel=()=>{this.cycle++;this.inFlight?.c.abort();this.inFlight=null;window.clearTimeout(this.expiry);this.expire()}
  private blur=()=>{this.paused=true;this.cancel()}
  private focus=()=>{this.paused=false;void this.check()}
  private visible=()=>{if(document.hidden)this.blur();else this.focus()}
  private pulse=()=>{if(!this.inFlight)void this.check()}
  check=async()=>{
    if(!this.listeners.size||this.inFlight||document.hidden||this.paused)return
    const c=new AbortController(),id=++this.cycle,start=performance.now();this.inFlight={c,id};this.last=start
    const abort=window.setTimeout(()=>{if(this.inFlight?.id===id){this.inFlight=null;c.abort();this.expire()}},NETWORK)
    try{
      const row=await this.api<{available:boolean;stamp:string}>(statusPath,{fresh:true,signal:c.signal})
      if(c.signal.aborted||this.cycle!==id||!this.listeners.size||document.hidden||this.paused)return
      if(row.available!==true||!validStamp(row.stamp)||performance.now()-start>=NETWORK){this.expire();return}
      this.expires=start+LIMIT;window.clearTimeout(this.expiry);this.expiry=window.setTimeout(this.expire,Math.max(0,this.expires-performance.now()))
      this.publish(row.stamp)
    }catch{if(!c.signal.aborted&&this.cycle===id)this.expire()}
    finally{window.clearTimeout(abort);if(this.inFlight?.id===id)this.inFlight=null}
  }
  subscribe=(f:()=>void)=>{
    this.listeners.add(f)
    if(this.listeners.size===1){
      openPulse();this.paused=document.hidden;window.addEventListener('blur',this.blur);window.addEventListener('focus',this.focus)
      document.addEventListener('visibilitychange',this.visible);window.addEventListener(pulses,this.pulse)
      this.interval=window.setInterval(()=>{if(performance.now()-this.last>=POLL-50)void this.check()},POLL);void this.check()
    }
    return ()=>{this.listeners.delete(f);if(this.listeners.size)return
      window.removeEventListener('blur',this.blur);window.removeEventListener('focus',this.focus);document.removeEventListener('visibilitychange',this.visible)
      window.removeEventListener(pulses,this.pulse);window.clearInterval(this.interval);closePulse();this.cancel()}
  }
}
export function speakerFence(api:Api){let f=caches.get(api);if(!f){f=new Fence(api);caches.set(api,f)}return f}
const noSubscription=()=>()=>{},empty=()=>EMPTY
export function useSpeakerLease(api:Api,enabled:boolean){
  const gate=useMemo(()=>speakerFence(api),[api])
  const state=useSyncExternalStore(enabled?gate.subscribe:noSubscription,enabled?gate.get:empty,empty)
  useEffect(()=>{if(enabled&&state.stamp&&!gate.valid(state.stamp))void gate.check()},[gate,state,enabled])
  return {gate,state}
}
