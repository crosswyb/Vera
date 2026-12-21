import {cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react'
import {afterEach,expect,it,vi} from 'vitest'
import {SpeakerProfileDetails} from '../components/settings/SpeakerProfileDetails'
import type {LocalApi} from '../components/meeting/LocalMeetingMaterials'
afterEach(()=>cleanup())
const id='a'.repeat(32),click=(n:string)=>fireEvent.click(screen.getByRole('button',{name:n}))
const valid={profile_id:id,state:'available',identity_version:2,identity:{version:2,display_name:'合成唐',alias:'合成别称',organization:'合成单位',is_self:false},sources:[
 {sample_id:'a',sample_version:1,state:'active',expires_at:2000000000,purposes:['enroll'],source:{meeting_id:'m',reference:{segment_id:'s',revision:2},start_ms:4000,end_ms:8000}},
 {sample_id:'b',sample_version:2,state:'removed',expires_at:null,purposes:[],source:null}]}
it('separates manually entered identity and eligible source anchors, no playback or arbitrary path',async()=>{
 const go=vi.fn();const api=vi.fn().mockResolvedValue(valid)
 render(<SpeakerProfileDetails api={api as LocalApi} id={id} current={()=>true} openSource={go}/>);expect(api).not.toHaveBeenCalled()
 click('核对身份和样本来源');await screen.findByText(/所有者手工填写：合成唐/)
 expect(screen.getAllByRole('button',{name:'定位到已授权原话'})).toHaveLength(1);click('定位到已授权原话')
 expect(go).toHaveBeenCalledWith('m','s');expect(screen.queryByRole('link')).toBeNull();expect(document.querySelector('audio')).toBeNull()
 expect(screen.getByText(/当前无权查看来源/)).toBeVisible()
 fireEvent.blur(window);expect(screen.queryByText(/合成单位/)).toBeNull()
})
it('requires explicit review and a version; forgotten voice can clear, not rename independent manual identity',async()=>{
 const api=vi.fn().mockResolvedValueOnce(valid).mockResolvedValueOnce({...valid,state:'forgotten',identity_version:3,identity:{...valid.identity,version:3,display_name:'合成乙'}})
 .mockResolvedValueOnce({...valid,state:'forgotten',identity_version:4,identity:null})
 render(<SpeakerProfileDetails api={api as LocalApi} id={id} current={()=>true}/>)
 click('核对身份和样本来源');await screen.findByText(/所有者手工填写/);click('编辑本机档案身份')
 fireEvent.change(screen.getByLabelText('档案显示称呼'),{target:{value:'合成乙'}});click('核对手工身份')
 expect(api).toHaveBeenCalledTimes(1);click('确认保存此档案身份');await screen.findByText(/所有者手工填写：合成乙/)
 expect(api.mock.calls[1][1].body).toMatchObject({expected_identity_version:2,confirmed:true,display_name:'合成乙',alias:'合成别称',organization:'合成单位'})
 expect(screen.queryByRole('button',{name:'编辑本机档案身份'})).toBeNull()
 click('清除手工身份…');click('确认清除手工身份');await screen.findByText(/尚未手工登记/)
 expect(api.mock.calls[2][1].body).toEqual({expected_identity_version:3,confirmed:true,display_name:null})
})
it('declines malformed details, never shows a stale historical purpose or identity after denial',async()=>{
 const api=vi.fn().mockResolvedValue({...valid,sources:[{...valid.sources[0],source:null}]})
 render(<SpeakerProfileDetails api={api as LocalApi} id={id} current={()=>true}/>);click('核对身份和样本来源')
 await waitFor(()=>expect(screen.getByText(/无法核对身份或来源/)).toBeVisible())
 expect(screen.queryByText(/所有者手工填写/)).toBeNull();expect(screen.queryByRole('button',{name:'定位到已授权原话'})).toBeNull()
})

it('withdraws one sample via its server version; shows partial inventory honestly',async()=>{
 const api=vi.fn().mockResolvedValueOnce({...valid,sources_partial:true}).mockResolvedValueOnce({sample_id:'a',sample_version:2,state:'cleanup_pending'})
   .mockResolvedValueOnce({...valid,sources:[{...valid.sources[1],state:'cleanup_pending'}]})
 render(<SpeakerProfileDetails api={api as LocalApi} id={id} current={()=>true}/>);click('核对身份和样本来源');await screen.findByText(/前 20 项/)
 click('撤回样本 1…');expect(api).toHaveBeenCalledTimes(1);click('确认撤回这个样本');await screen.findByText(/已收到撤回所选样本/)
 expect(api.mock.calls[1][0]).toBe('/live/v2/speaker-profiles/samples/a/remove');expect(api.mock.calls[1][1].body).toEqual({expected_sample_version:1})
 expect(screen.queryByRole('button',{name:'定位到已授权原话'})).toBeNull()
})
