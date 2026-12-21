import {Fragment,createContext,type ReactNode} from 'react'
import type {LocalApi} from './LocalMeetingMaterials'
import {useSpeakerLease} from '../../lib/speakerViewLease'

// Production does not mount these QA surfaces. Only a neutral version goes across windows.
// A changed generation destroys descendants: draft names, plaintext, query and delayed reads go with it.
export const SpeakerEpoch=createContext(0)
export function SpeakerViewFence({api,children,preserveShell=false}:{api:LocalApi;children:ReactNode;preserveShell?:boolean}){
  const {state,gate}=useSpeakerLease(api,true)
  return state.stamp&&gate.valid(state.stamp)?preserveShell?<SpeakerEpoch.Provider value={state.generation}>{children}</SpeakerEpoch.Provider>:<Fragment key={state.generation}>{children}</Fragment>:
    <span role="status" className="text-xs text-[var(--muted)]">正在核对本机可见范围；旧内容不可用。</span>
}
