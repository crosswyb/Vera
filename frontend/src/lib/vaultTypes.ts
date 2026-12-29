import type { ApiRequestOptions } from './api'

export type VaultApi = <T = unknown>(path:string, opts?:ApiRequestOptions)=>Promise<T>
export const outputNames: Record<string,string> = {minutes:'完整会议纪要',personal:'个人会议笔记',verification:'问题查证档案',note:'我写的手记',knowledge:'知识页',transcript:'全文',audio:'录音'}
export const purposeNames: Record<string,string> = {ask:'问答',understand:'理解',verify:'查证线索',organize:'整理'}
export const sectionNames:Record<string,string>={focus:'全场重点',overview:'概述',discussion:'讨论',positions:'观点',needs:'需求',decisions:'决定',actions:'全部工作',personal:'与我相关',questions:'未决',verification:'查证',materials:'资料',sources:'原话',definition:'定义',principle:'原则',method:'方法'}
export interface VaultLayout {name:string;title_prefix:string;date_style:'iso'|'cn'|'none';tags:string[];properties:Record<string,string>;tasks:'checkbox'|'plain'}
export interface Vault {
  id: string
  name: string
  epoch: number
  enabled: boolean
  paused?: boolean
  excluded?: boolean
  shared: boolean
  sync_location?: boolean
  auto: boolean
  document_auto?: boolean
  document_transcript?: boolean
  independent_transcript?: boolean
  outputs: string[]
  folder: string
  folders?: Record<string, string>
  quotes: boolean
  read_folders: string[]
  match_folders: string[]
  purposes: string[]
  knowledge_modes?: Record<string, string>
  template: string
  template_sections?: string[]
  saved_templates?: { id: string; name: string }[]
  template_layout?: VaultLayout
}
// Older grants predate the separate attachment switch.
export function allowsStandaloneTranscript(vault: Vault) {
  return vault.outputs.includes('transcript') &&
    (vault.independent_transcript ?? !vault.document_transcript)
}

export type VaultDocumentState =
  | 'not_saved' | 'current' | 'outdated' | 'edited' | 'missing'
  | 'pending' | 'excluded' | 'stale' | 'blocked'
export interface VaultDocument {
  vault_id: string
  state: VaultDocumentState
  transcript_state?: VaultDocumentState
  id?: string
  path?: string
  rev?: number
  source_revision?: number
  draft?: boolean
  message?: string
}
export interface VaultTemplate {id:string;label:string;sections:string[]}
export interface VaultIndex {vaults:Vault[];templates:VaultTemplate[]}
export const btn='rounded-md border border-[var(--line)] px-2.5 py-1.5 text-[13px] text-[var(--text)] disabled:opacity-50 hover:border-[var(--accent)]'
export const input='min-w-0 rounded-md border border-[var(--line)] bg-[var(--surface)] px-2 py-1.5 text-[13px]'
export function lineList(value:string){return [...new Set(value.split('\n').map(x=>x.trim()).filter(Boolean))]}
export function toggle(list:string[],value:string){return list.includes(value)?list.filter(x=>x!==value):[...list,value]}
export function message(e:unknown){return e instanceof Error?e.message:'读取失败，请重试。'}
