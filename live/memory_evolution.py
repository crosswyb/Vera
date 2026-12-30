"""Pure deterministic cross-meeting memory evolution engine (V3.1 Phase B).

Implements V3.1 §03-§06, §07.4, §10.1-10.2, §11.1-11.3, and F2/F3/F5:
- 4 modalities (proposed / confirmed / qualified / progress)
- 6 internal relations (add / supplement / replace / suspend / revoke / resume)
- Fixed-slot fact contract (no free-form `fields` dict) + local aspect_key normalization
- Entry-level + relation-level two-layer isolated parsing
- Chinese pinyin / near-homophone / alias / soft-context disambiguation + hard exclusions
- <= 2 KiB single-project historical context catalog builder (never truncates qualifiers)
- Deterministic issue resolution (including M55 `time_trusted=False` isolation,
  anti-resurrection after source deletion, and `source_root` lineage deduplication)
- Safe evidence rebinding and v10/v11 compatibility helpers

Pure logic only: zero database, network, vector-service, or filesystem I/O.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
import math
import time
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from live.memory_learning_quality import (
    DIRECT_MAX_EVIDENCE,
    contains_credential_instruction,
    missing_prerequisite,
)
from live.memory_preferences import folded
from live.output_validation import issues_for
from live.workbench_contracts import Contract


# ---------------------------------------------------------------------------
# Constants & Type Aliases
# ---------------------------------------------------------------------------

WRITER_PIPELINE_V10 = 10
WRITER_PIPELINE_V11 = 11
SCHEMA_VERSION_V11 = 1

RECORD_KIND_FACT = "wb_memory_fact"
RECORD_KIND_ISSUE = "wb_memory_issue"
RECORD_KIND_LOOKUP = "wb_memory_lookup"
RECORD_KIND_FACT_JOB = "wb_memory_fact_job"

EVOLUTION_FLAG_ENV = "VERA_MEMORY_EVOLUTION_V2"

DEFAULT_CONTEXT_MAX_BYTES = 2048
MAX_CONTEXT_CANDIDATES = 20
SOFT_CONTEXT_WINDOW_SECONDS = 300.0
IMMEDIATE_TURN_CONTINUITY_SECONDS = 45.0
UNDO_WINDOW_SECONDS = 5.0

FACT_KINDS = ("decision", "work_item", "action_item", "rule", "term", "verification")
MODALITIES = ("proposed", "confirmed", "qualified", "progress")
RELATIONS = ("add", "supplement", "replace", "suspend", "revoke", "resume")
MATCH_LEVELS = ("exact", "probable", "meeting_only")
RESOLUTION_STATUSES = (
    "active",
    "future",
    "conditional",
    "suspended",
    "revoked",
    "disputed",
    "historical_only",
    "proposed_or_unsupported",
)
TIME_PRECISIONS = ("second", "minute", "day", "unknown")
QUALIFIER_ROLES = (
    "requirement",
    "condition",
    "prerequisite",
    "exception",
    "risk",
    "reconsideration",
    "scope",
    "scope_note",
    "deadline",
    "condition_met",
)
PROGRESS_STAGES = (
    "assigned",
    "promised",
    "ordered",
    "arrived",
    "scheduled",
    "deployed",
    "accepted",
    "reopened",
    "cancelled",
)
V10_ALLOWED_STORED_STATUSES = frozenset({"active", "disabled", "forgotten", "unavailable"})

FactKind = Literal["decision", "work_item", "action_item", "rule", "term", "verification"]
Modality = Literal["proposed", "confirmed", "qualified", "progress"]
Relation = Literal["add", "supplement", "replace", "suspend", "revoke", "resume"]
MatchLevel = Literal["exact", "probable", "meeting_only"]
ResolutionStatus = Literal[
    "active",
    "future",
    "conditional",
    "suspended",
    "revoked",
    "disputed",
    "historical_only",
    "proposed_or_unsupported",
]
TimePrecision = Literal["second", "minute", "day", "unknown"]
QualifierRole = Literal[
    "requirement",
    "condition",
    "prerequisite",
    "exception",
    "risk",
    "reconsideration",
    "scope",
    "scope_note",
    "deadline",
    "condition_met",
]

# V3.1 §7.2 & §10.4 In-Meeting Realtime Reminder Budgets
COARSE_SCREEN_BUDGET_MS = 15.0
SELF_CORRECTION_MIN_SECONDS = 2.0
MIN_STABILITY_WAIT_SECONDS = 2.5
DEFAULT_STABILITY_WAIT_SECONDS = 3.0
MAX_STABILITY_WAIT_SECONDS = 3.5
INCOMPLETE_TURN_EXTENSION_SECONDS = 0.5
BUDGET_T6_MINUS_T0_MAX_SECONDS = 6.0
BUDGET_T6_MINUS_T1_MAX_SECONDS = 5.0
BUDGET_T6_MINUS_T3_MAX_SECONDS = 6.0
FLASH_OBSERVATION_WINDOW_SECONDS = 5.0
ALERT_KINDS = ("decision_diff", "condition_or_risk", "commitment_followup")
AlertKind = Literal["decision_diff", "condition_or_risk", "commitment_followup"]


def is_evolution_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Check emergency circuit-breaker `VERA_MEMORY_EVOLUTION_V2` (default enabled)."""
    source = os.environ if env is None else env
    raw = str(source.get(EVOLUTION_FLAG_ENV, "1")).strip().lower()
    return raw not in {"0", "false", "off", "no", "disabled"}


# ---------------------------------------------------------------------------
# Pure-Python Cross-Platform Toneless Pinyin & Phonetic Skeleton Table
# ---------------------------------------------------------------------------

_PINYIN_SYLLABLE_CHARS: dict[str, str] = {
    "a": "啊阿", "ai": "埃挨哎唉哀皑癌蔼矮艾碍爱隘", "an": "鞍氨安俺按暗岸胺案", "ang": "肮昂盎", "ao": "凹敖熬翱袄傲奥懊澳",
    "ba": "芭捌扒叭吧笆八疤巴拔跋靶把耙坝霸罢爸", "bai": "白柏百摆佰败拜稗", "ban": "斑班搬扳般颁板版扮拌伴瓣半办绊", "bang": "邦帮梆榜膀绑棒磅蚌镑傍谤",
    "bao": "苞胞包褒薄雹保堡饱宝抱报暴豹鲍爆", "bei": "杯碑悲卑北辈背贝钡倍狈备惫焙被", "ben": "奔苯本笨", "beng": "崩绷甭泵蹦迸",
    "bi": "逼鼻比鄙笔彼碧蓖蔽毕毙毖币庇痹闭敝弊必壁臂避陛", "bian": "鞭边编贬扁便变卞辨辩辫遍", "biao": "标彪膘表", "bie": "鳖憋别瘪", "bin": "彬斌濒滨宾摈镔",
    "bing": "兵冰柄丙秉饼炳病并", "bo": "剥玻菠播拨钵波博勃搏铂箔伯帛舶脖膊渤驳卜", "bu": "捕哺补埠不布步簿部怖埔", "ca": "擦", "cai": "猜裁材才财睬踩采彩菜蔡",
    "can": "餐参蚕残惭惨灿", "cang": "苍舱仓沧藏", "cao": "操糙槽曹草", "ce": "厕策侧册测", "ceng": "层蹭曾", "cha": "插叉茬茶查碴搽察岔差诧",
    "chai": "拆柴豺", "chan": "搀掺蝉馋谗缠铲产阐颤", "chang": "昌猖场尝常偿肠厂敞畅唱倡", "chao": "超抄钞朝嘲潮巢吵炒", "che": "车扯撤掣彻澈",
    "chen": "郴臣辰尘晨忱沉陈趁衬宸", "cheng": "撑称城橙成呈乘程惩澄诚承逞骋秤", "chi": "吃痴持池迟弛驰耻齿侈尺赤翅斥炽", "chong": "充冲虫崇宠",
    "chou": "抽酬畴踌稠愁筹仇绸瞅丑臭", "chu": "初出橱厨躇锄雏滁除楚础储矗搐触处畜", "chuai": "揣", "chuan": "川穿椽传船喘串", "chuang": "疮窗幢床闯创",
    "chui": "吹炊捶锤垂", "chun": "春椿醇唇淳纯蠢", "chuo": "戳绰", "ci": "疵茨磁雌辞慈瓷词此刺赐次伺", "cong": "聪葱囱匆从丛", "cou": "凑",
    "cu": "粗醋簇促", "cuan": "蹿篡窜", "cui": "摧崔催脆瘁粹淬翠", "cun": "村存寸", "cuo": "磋撮搓措挫错", "da": "搭达答瘩打大",
    "dai": "呆歹傣戴带殆代贷袋待逮怠", "dan": "耽担丹单郸掸胆旦氮但惮淡诞弹蛋", "dang": "当挡党荡档", "dao": "刀捣蹈倒岛祷导到稻悼道盗", "de": "德得的地",
    "deng": "蹬灯登等瞪凳邓", "di": "堤低滴迪敌笛狄涤翟嫡抵底蒂第帝弟递缔", "dian": "颠掂滇碘点典靛垫电佃甸店惦奠淀殿", "diao": "碉叼雕凋刁掉吊钓调",
    "die": "跌爹碟蝶迭谍叠", "ding": "丁盯叮钉顶鼎锭定订", "diu": "丢", "dong": "东冬董懂动栋侗恫冻洞", "dou": "兜抖斗陡豆逗痘都",
    "du": "督毒犊独读堵睹赌杜镀肚度渡妒", "duan": "端短锻段断缎", "dui": "堆兑队对", "dun": "墩吨蹲敦顿囤钝盾遁", "duo": "掇哆多夺垛躲朵跺舵剁惰堕",
    "e": "蛾峨鹅俄额讹娥恶厄扼遏鄂饿", "en": "恩", "er": "而儿耳尔饵洱二贰", "fa": "发罚筏伐乏阀法珐", "fan": "藩帆番翻樊矾钒繁凡烦反返范贩犯饭泛",
    "fang": "坊芳方肪房防妨仿访纺放", "fei": "菲非啡飞肥匪诽吠肺废沸费", "fen": "芬酚吩氛分纷坟焚汾粉奋份忿愤粪", "feng": "丰封枫蜂峰锋风疯烽逢冯缝讽奉凤",
    "fou": "否", "fu": "佛夫敷肤孵扶拂辐幅氟符伏俘服浮涪福袱弗甫抚辅俯釜斧腑府腐赴副覆赋复傅付阜父腹负富讣附妇缚咐", "ga": "噶嘎", "gai": "该改概钙盖溉",
    "gan": "干甘杆柑竿肝赶感秆敢赣", "gang": "冈刚钢缸肛纲岗港杠", "gao": "篙皋高膏羔糕搞镐稿告", "ge": "哥歌搁戈鸽胳疙割革葛格阁隔铬个各咯", "gei": "给",
    "gen": "根跟", "geng": "耕更庚羹埂耿梗", "gong": "工攻功恭龚供躬公宫弓巩汞拱贡共", "gou": "钩勾沟苟狗垢构购够", "gu": "辜菇咕箍估沽孤姑鼓古蛊骨谷股故顾固雇",
    "gua": "刮瓜剐寡挂褂", "guai": "乖拐怪", "guan": "棺关官冠观管馆罐惯灌贯", "guang": "光广逛", "gui": "瑰规圭硅归龟闺轨鬼诡癸桂柜跪贵刽",
    "gun": "辊滚棍", "guo": "锅郭国果裹过", "ha": "蛤哈", "hai": "骸孩海氦亥害骇还咳", "han": "酣憨邯韩含涵寒函喊罕翰撼捍旱憾悍焊汗汉瀚",
    "hang": "夯杭航", "hao": "壕嚎豪毫郝好耗号浩貉", "he": "呵喝荷菏核禾和何合盒阂河涸赫褐鹤贺", "hei": "嘿黑", "hen": "痕很狠恨", "heng": "哼亨横衡恒",
    "hong": "轰哄烘虹鸿洪宏弘红", "hou": "喉侯猴吼厚候后", "hu": "呼乎忽瑚壶葫胡蝴狐糊湖弧虎唬护互沪户", "hua": "花哗华猾滑画划化话", "huai": "槐徊怀淮坏",
    "huan": "欢环桓缓换患唤痪豢焕涣宦幻", "huang": "荒慌黄磺蝗簧皇凰惶煌晃幌恍谎", "hui": "灰挥辉徽恢蛔回毁悔慧卉惠晦贿秽会烩汇讳诲绘", "hun": "荤昏婚魂浑混",
    "huo": "豁活伙火获或惑霍货祸", "ji": "击圾基机畸稽积箕肌饥迹激讥鸡姬绩缉吉极棘辑籍集及急疾汲即嫉级挤几脊己蓟技冀季伎祭剂悸济寄寂计记既忌际妓继纪藉",
    "jia": "嘉枷夹佳家加荚颊贾甲钾假稼价架驾嫁茄镓", "jian": "歼监坚尖笺间煎兼肩艰奸缄茧检柬碱硷拣捡简俭剪减荐鉴践贱见键箭件健舰剑饯渐溅涧建", "jiang": "僵姜将浆江疆蒋桨奖讲匠酱降",
    "jiao": "蕉椒礁焦胶交郊浇骄娇搅铰矫侥脚狡角饺缴绞剿教酵轿较叫窖", "jie": "揭接皆秸街阶截劫节桔杰捷睫竭洁结解姐戒芥界借介疥诫届", "jin": "巾筋斤金今津襟紧锦仅谨进靳晋禁近烬浸尽劲瑾",
    "jing": "荆兢茎睛晶鲸京惊精粳经井警景颈静境敬镜径痉靖竟竞净璟", "jiong": "炯窘", "jiu": "揪究纠玖韭久灸九酒厩救旧臼舅咎就疚",
    "ju": "鞠拘狙疽居驹菊局咀矩举沮聚拒据巨具距踞锯俱句惧炬剧", "juan": "捐鹃娟倦眷卷绢", "jue": "嚼撅攫抉掘倔爵觉决诀绝", "jun": "均菌钧军君峻俊竣浚郡骏",
    "ka": "喀咖卡", "kai": "开揩楷凯慨铠锴", "kan": "槛刊堪勘坎砍看", "kang": "康慷糠扛抗亢炕", "kao": "考拷烤靠", "ke": "坷苛柯棵磕颗科壳可渴克刻客课",
    "ken": "肯啃垦恳", "keng": "坑吭", "kong": "空恐孔控", "kou": "抠口扣寇", "ku": "枯哭窟苦酷库裤", "kua": "夸垮挎跨胯",
    "kuai": "块筷侩快", "kuan": "宽款", "kuang": "匡筐狂框矿眶旷况", "kui": "亏盔岿窥葵奎魁傀馈愧溃", "kun": "坤昆捆困鲲", "kuo": "括扩廓阔",
    "la": "垃拉喇蜡腊辣啦", "lai": "莱来赖", "lan": "蓝婪栏拦篮阑兰澜谰揽览懒缆烂滥", "lang": "琅榔狼廊郎朗浪", "lao": "捞劳牢老佬姥酪烙涝", "le": "乐了",
    "lei": "勒雷镭蕾磊累儡垒擂肋类泪", "leng": "棱楞冷", "li": "厘梨犁黎篱狸离漓理李里鲤礼莉荔吏栗丽厉励砾历利傈例俐痢立粒沥隶力璃哩", "lia": "俩",
    "lian": "联莲连镰廉怜涟帘敛脸链恋炼练", "liang": "粮凉梁粱良两辆量晾亮谅", "liao": "撩聊僚疗燎寥辽潦撂镣廖料", "lie": "列裂烈劣猎",
    "lin": "琳林磷霖临邻鳞淋凛赁吝拎麟", "ling": "玲菱零龄铃伶羚凌灵陵岭领另令", "liu": "溜琉榴硫馏留刘瘤流柳六", "long": "龙聋咙笼窿隆垄拢陇",
    "lou": "楼娄搂篓漏陋", "lu": "芦卢颅庐炉掳卤虏鲁麓碌露路赂鹿潞禄录陆戮驴吕铝侣旅履屡缕虑氯律率滤绿璐", "luan": "峦挛孪滦卵乱", "lue": "掠略",
    "lun": "抡轮伦仑沦纶论", "luo": "萝螺罗逻锣箩骡裸落洛骆络", "ma": "妈麻玛码蚂马骂嘛吗", "mai": "埋买麦卖迈脉", "man": "瞒馒蛮满蔓曼慢漫谩",
    "mang": "芒茫盲氓忙莽", "mao": "猫茅锚毛矛铆卯茂冒帽貌贸", "me": "么", "mei": "玫枚梅酶霉煤没眉媒镁每美昧寐妹媚", "men": "门闷们",
    "meng": "萌蒙檬盟锰猛梦孟", "mi": "眯醚靡糜迷谜弥米秘觅泌蜜密幂", "mian": "棉眠绵冕免勉娩缅面", "miao": "苗描瞄藐秒渺庙妙", "mie": "蔑灭",
    "min": "民抿皿敏悯闽", "ming": "明螟鸣铭名命", "miu": "谬", "mo": "摸摹蘑模膜磨摩魔抹末莫墨默沫漠寞陌", "mou": "谋牟某",
    "mu": "拇牡亩姆母墓暮幕募慕木目睦牧穆", "na": "拿哪呐钠那娜纳", "nai": "氖乃奶耐奈", "nan": "南男难", "nang": "囊", "nao": "挠脑恼闹淖",
    "ne": "呢", "nei": "馁内", "nen": "嫩", "neng": "能", "ni": "妮霓倪泥尼拟你匿腻逆溺", "nian": "蔫拈年碾撵捻念", "niang": "娘酿",
    "niao": "鸟尿", "nie": "捏聂孽啮镊镍涅", "nin": "您", "ning": "柠狞凝宁拧泞", "niu": "牛扭钮纽", "nong": "脓浓农弄", "nu": "奴努怒女",
    "nuan": "暖", "nue": "虐疟", "nuo": "挪懦糯诺", "o": "哦", "ou": "欧鸥殴藕呕偶沤", "pa": "啪趴爬帕怕琶", "pai": "拍排牌徘湃派",
    "pan": "攀潘盘磐盼畔判叛", "pang": "乓庞旁耪胖", "pao": "抛咆刨炮袍跑泡", "pei": "呸胚培裴赔陪配佩沛", "pen": "喷盆",
    "peng": "砰抨烹澎彭蓬棚硼篷膨朋鹏捧碰", "pi": "辟坯砒霹批披劈琵毗啤脾疲皮匹痞僻屁譬", "pian": "篇偏片骗", "piao": "飘漂瓢票", "pie": "撇瞥",
    "pin": "拼频贫品聘", "ping": "乒坪苹萍平凭瓶评屏", "po": "泊坡泼颇婆破魄迫粕", "pou": "剖", "pu": "脯扑铺仆莆葡菩蒲朴圃普浦谱曝瀑璞",
    "qi": "期欺栖戚妻七凄漆柒沏其棋奇歧畦崎脐齐旗祈祁骑起岂乞企启契砌器气迄弃汽泣讫麒", "qia": "掐恰洽", "qian": "牵扦钎铅千迁签仟谦乾黔钱钳前潜遣浅谴堑嵌欠歉",
    "qiang": "枪呛腔羌墙蔷强抢", "qiao": "橇锹敲悄桥瞧乔侨巧鞘撬翘峭俏窍", "qie": "切且怯窃", "qin": "钦侵亲秦琴勤芹擒禽寝沁",
    "qing": "青轻氢倾卿清擎晴氰情顷请庆", "qiong": "琼穷", "qiu": "秋丘邱球求囚酋泅", "qu": "趋区蛆曲躯屈驱渠取娶龋趣去", "quan": "圈颧权醛泉全痊拳犬券劝",
    "que": "缺炔瘸却鹊榷确雀", "qun": "裙群", "ran": "然燃冉染", "rang": "瓤壤攘嚷让", "rao": "饶扰绕", "re": "惹热",
    "ren": "壬仁人忍韧任认刃妊纫", "reng": "扔仍", "ri": "日", "rong": "戎茸蓉荣融熔溶容绒冗榕镕", "rou": "揉柔肉", "ru": "茹蠕儒孺如辱乳汝入褥",
    "ruan": "软阮", "rui": "蕊瑞锐睿", "run": "闰润", "ruo": "若弱", "sa": "撒洒萨", "sai": "腮鳃塞赛", "san": "三叁伞散",
    "sang": "桑嗓丧", "sao": "搔骚扫嫂", "se": "瑟色涩", "sen": "森", "seng": "僧", "sha": "莎砂杀刹沙纱傻啥煞厦", "shai": "筛晒",
    "shan": "珊苫杉山删煽衫闪陕擅赡膳善汕扇缮", "shang": "墒伤商赏晌上尚裳", "shao": "梢捎稍烧芍勺韶少哨邵绍", "she": "奢赊蛇舌舍赦摄射慑涉社设", "shei": "谁",
    "shen": "砷申呻伸身深娠绅神沈审婶甚肾慎渗什", "sheng": "声生甥牲升绳省盛剩胜圣",
    "shi": "匙师失狮施湿诗尸虱十石拾时食蚀实识史矢使屎驶始式示士世柿事拭誓逝势是嗜噬适仕侍释饰氏市恃室视试", "shou": "收手首守寿授售受瘦兽",
    "shu": "蔬枢梳殊抒输叔舒淑疏书赎孰熟薯暑曙署蜀黍鼠属术述树束戍竖墅庶数漱恕", "shua": "刷耍", "shuai": "摔衰甩帅", "shuan": "栓拴", "shuang": "霜双爽",
    "shui": "水睡税", "shun": "吮瞬顺舜", "shuo": "说硕朔烁铄", "si": "斯撕嘶思私司丝死肆寺嗣四似饲巳", "song": "松耸怂颂送宋讼诵", "sou": "搜艘擞嗽",
    "su": "苏酥俗素速粟僳塑溯宿诉肃", "suan": "酸蒜算", "sui": "虽隋随绥髓碎岁穗遂隧祟", "sun": "孙损笋", "suo": "蓑梭唆缩琐索锁所",
    "ta": "塌他它她塔獭挞蹋踏拓", "tai": "胎苔抬台泰酞太态汰", "tan": "坍摊贪瘫滩坛檀痰潭谭谈坦毯袒碳探叹炭", "tang": "汤塘搪堂棠膛唐糖倘躺淌趟烫",
    "tao": "掏涛滔绦萄桃逃淘陶讨套", "te": "特", "teng": "藤腾疼誊", "ti": "梯剔踢锑提题蹄啼体替嚏惕涕剃屉", "tian": "天添填田甜恬舔腆",
    "tiao": "挑条迢眺跳", "tie": "贴铁帖", "ting": "厅听烃汀廷停亭庭挺艇", "tong": "通桐酮瞳同铜彤童桶捅筒统痛", "tou": "偷投头透",
    "tu": "凸秃突图徒途涂屠土吐兔", "tuan": "湍团", "tui": "推颓腿蜕褪退", "tun": "吞屯臀", "tuo": "拖托脱鸵陀驮驼椭妥唾", "wa": "挖哇蛙洼娃瓦袜",
    "wai": "歪外", "wan": "豌弯湾玩顽丸烷完碗挽晚皖惋宛婉万腕", "wang": "汪王亡枉网往旺望忘妄", "wei": "威巍微危韦违桅围唯惟为潍维苇萎委伟伪尾纬未蔚味畏胃喂魏位渭谓尉慰卫",
    "wen": "瘟温蚊文闻纹吻稳紊问", "weng": "嗡翁瓮", "wo": "挝蜗涡窝我斡卧握沃", "wu": "巫呜钨乌污诬屋无芜梧吾吴毋武五捂午舞伍侮坞戊雾晤物勿务悟误",
    "xi": "昔熙析西硒矽晰嘻吸锡牺稀息希悉膝夕惜熄烯溪汐犀檄袭席习媳喜铣洗系隙戏细", "xia": "瞎虾匣霞辖暇峡侠狭下夏吓", "xian": "掀锨先仙鲜纤咸贤衔舷闲涎弦嫌显险现献县腺馅羡宪陷限线",
    "xiang": "相厢镶香箱襄湘乡翔祥详想响享项巷橡像向象", "xiao": "萧硝霄哮嚣销消宵淆晓小孝校肖啸笑效", "xie": "楔些歇蝎鞋协挟携邪斜胁谐写械卸蟹懈泄泻谢屑",
    "xin": "薪芯锌欣辛新忻心信衅鑫", "xing": "星腥猩惺兴刑型形邢行醒幸杏性姓", "xiong": "兄凶胸匈汹雄熊", "xiu": "休修羞朽嗅锈秀袖绣",
    "xu": "墟戌需虚嘘须徐许蓄酗叙旭序恤絮婿绪续吁", "xuan": "轩喧宣悬旋玄选癣眩绚瑄璇", "xue": "削靴薛学穴雪血", "xun": "勋熏循旬询寻驯巡殉汛训讯逊迅",
    "ya": "压押鸦鸭呀丫芽牙蚜崖衙涯雅哑亚讶轧", "yan": "焉咽阉烟淹盐严研蜒岩延言颜阎炎沿奄掩眼衍演艳堰燕厌砚雁唁彦焰宴谚验", "yang": "殃央鸯秧杨扬佯疡羊洋阳氧仰痒养样漾",
    "yao": "邀腰妖瑶摇尧遥窑谣姚咬舀药要耀钥曜", "ye": "椰噎耶爷野冶也页掖业叶曳腋夜液",
    "yi": "一壹医揖铱依伊衣颐夷遗移仪胰疑沂宜姨彝椅蚁倚已乙矣以艺抑易邑屹亿役臆逸肄疫亦裔意毅忆义益溢诣议谊译异翼翌绎翊镒", "yin": "茵荫因殷音阴姻吟银淫寅饮尹引隐印",
    "ying": "英樱婴鹰应缨莹萤营荧蝇迎赢盈影颖硬映", "yo": "哟", "yong": "拥佣臃痈庸雍踊蛹咏泳涌永恿勇用", "you": "幽优悠忧尤由邮铀犹油游酉有友右佑釉诱又幼",
    "yu": "迂淤于盂榆虞愚舆余俞逾鱼愉渝渔隅予娱雨与屿禹宇语羽玉域芋郁遇喻峪御愈欲狱育誉浴寓裕预豫驭", "yuan": "鸳渊冤元垣袁原援辕园员圆猿源缘远苑愿怨院", "yue": "曰约越跃岳粤月悦阅",
    "yun": "耘云郧匀陨允运蕴酝晕韵孕", "za": "匝砸杂咋", "zai": "栽哉灾宰载再在", "zan": "咱攒暂赞", "zang": "赃脏葬",
    "zao": "遭糟凿藻枣早澡蚤躁噪造皂灶燥", "ze": "责择则泽", "zei": "贼", "zen": "怎", "zeng": "增憎赠", "zha": "扎喳渣札铡闸眨栅榨乍炸诈柞",
    "zhai": "摘斋宅窄债寨", "zhan": "瞻毡詹粘沾盏斩辗崭展蘸栈占战站湛绽", "zhang": "长樟章彰漳张掌涨杖丈帐账仗胀瘴障", "zhao": "招昭找沼赵照罩兆肇召爪",
    "zhe": "遮折哲蛰辙者锗蔗这浙着", "zhen": "珍斟真甄砧臻贞针侦枕疹诊震振镇阵帧", "zheng": "蒸挣睁征狰争怔整拯正政症郑证",
    "zhi": "芝枝支吱蜘知肢脂汁之织职直植殖执值侄址指止趾只旨纸志挚掷至致置帜峙制智秩稚质炙痔滞治窒", "zhong": "中盅忠钟衷终种肿重仲众", "zhou": "舟周州洲诌粥轴肘帚咒皱宙昼骤",
    "zhu": "珠株蛛朱猪诸诛逐竹烛煮拄瞩嘱主著柱助蛀贮铸筑住注祝驻", "zhua": "抓", "zhuai": "拽", "zhuan": "专砖转撰赚篆", "zhuang": "桩庄装妆撞壮状",
    "zhui": "椎锥追赘坠缀", "zhun": "谆准", "zhuo": "捉拙卓桌茁酌啄灼浊", "zi": "兹咨资姿滋淄孜紫仔籽滓子自渍字", "zong": "鬃棕踪宗综总纵",
    "zou": "邹走奏揍", "zu": "租足卒族祖诅阻组", "zuan": "钻纂", "zui": "嘴醉最罪", "zun": "尊遵", "zuo": "琢昨左佐做作坐座",
}

_POLYPHONE_READINGS: dict[str, tuple[str, ...]] = {
    "行": ("xing", "hang"),
    "重": ("zhong", "chong"),
    "长": ("chang", "zhang"),
    "省": ("sheng", "xing"),
    "调": ("diao", "tiao"),
    "单": ("dan", "shan", "chan"),
    "曾": ("zeng", "ceng"),
    "厦": ("xia", "sha"),
    "乐": ("le", "yue"),
    "朝": ("zhao", "chao"),
    "传": ("chuan", "zhuan"),
    "藏": ("cang", "zang"),
    "参": ("can", "shen", "cen"),
    "差": ("cha", "chai", "ci"),
    "率": ("lv", "shuai", "lu"),
    "绿": ("lv", "lu"),
    "模": ("mo", "mu"),
    "壳": ("ke", "qiao"),
    "宿": ("su", "xiu"),
    "盛": ("sheng", "cheng"),
    "解": ("jie", "xie"),
    "奇": ("qi", "ji"),
    "系": ("xi", "ji"),
    "乘": ("cheng", "sheng"),
    "稽": ("ji", "qi"),
    "仇": ("chou", "qiu"),
    "区": ("qu", "ou"),
    "查": ("cha", "zha"),
    "柏": ("bai", "bo"),
    "朴": ("pu", "piao"),
    "蔚": ("wei", "yu"),
    "便": ("bian", "pian"),
    "薄": ("bao", "bo"),
    "泊": ("po", "bo"),
    "称": ("cheng", "chen"),
    "给": ("gei", "ji"),
    "数": ("shu", "shuo"),
    "都": ("dou", "du"),
}

_CHAR_TO_PINYIN: dict[str, tuple[str, ...]] = {}
for _syl, _chars in _PINYIN_SYLLABLE_CHARS.items():
    for _ch in _chars:
        _existing = _CHAR_TO_PINYIN.get(_ch, ())
        if _syl not in _existing:
            _CHAR_TO_PINYIN[_ch] = (*_existing, _syl)
for _ch, _readings in _POLYPHONE_READINGS.items():
    _merged = list(_readings)
    for _s in _CHAR_TO_PINYIN.get(_ch, ()):
        if _s not in _merged:
            _merged.append(_s)
    _CHAR_TO_PINYIN[_ch] = tuple(_merged)


@lru_cache(maxsize=8192)
def _phonetic_syllable_skeleton(syllable: str) -> str:
    """Fold Mandarin ASR near-homophones (zh/ch/sh->z/c/s, ing/eng/ang->in/en/an, lv->lu)."""
    s = syllable.lower().replace("ü", "v")
    if s.startswith(("zh", "ch", "sh")):
        s = s[0] + s[2:]
    elif s.startswith("l"):
        s = "n" + s[1:]
    s = s.replace("lv", "lu").replace("nv", "nu").replace("v", "u")
    if s.endswith("ing"):
        s = s[:-3] + "in"
    elif s.endswith("eng"):
        s = s[:-3] + "en"
    elif s.endswith("ang"):
        s = s[:-3] + "an"
    return s


@lru_cache(maxsize=8192)
def _romanize_tokens(text: str, *, skeleton: bool, max_variants: int = 8) -> tuple[str, ...]:
    norm = folded(text or "")
    if not norm:
        return ()
    slots: list[tuple[str, ...]] = []
    ascii_buf: list[str] = []

    def flush_ascii() -> None:
        if ascii_buf:
            tok = "".join(ascii_buf)
            ascii_buf.clear()
            slots.append((_phonetic_syllable_skeleton(tok) if skeleton else tok,))

    for ch in norm:
        if ch in _CHAR_TO_PINYIN:
            flush_ascii()
            readings = _CHAR_TO_PINYIN[ch]
            if skeleton:
                dedup = tuple(dict.fromkeys(_phonetic_syllable_skeleton(r) for r in readings))
                slots.append(dedup)
            else:
                slots.append(readings)
        elif ch.isascii() and ch.isalnum():
            ascii_buf.append(ch)
        elif "\u4e00" <= ch <= "\u9fff":
            flush_ascii()
            slots.append((ch,))
        else:
            flush_ascii()
    flush_ascii()
    if not slots:
        return ()

    variants: list[str] = [""]
    for choices in slots:
        nxt: list[str] = []
        for prefix in variants:
            for choice in choices:
                candidate = prefix + choice
                if candidate not in nxt:
                    nxt.append(candidate)
                if len(nxt) >= max_variants:
                    break
            if len(nxt) >= max_variants:
                break
        variants = nxt
    return tuple(v for v in variants if v)


def toneless_pinyin_variants(text: str, *, max_variants: int = 8) -> tuple[str, ...]:
    """Generate toneless pinyin forms (including polyphone expansions) for recall."""
    return _romanize_tokens(text, skeleton=False, max_variants=max_variants)


def phonetic_skeleton_variants(text: str, *, max_variants: int = 8) -> tuple[str, ...]:
    """Generate Mandarin ASR near-homophone skeleton keys (e.g., 星桥 ~ 新桥)."""
    return _romanize_tokens(text, skeleton=True, max_variants=max_variants)


# ---------------------------------------------------------------------------
# Text, Quantity, Scope & Aspect Normalization Helpers
# ---------------------------------------------------------------------------

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMERAL_RE = re.compile(r"[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?")
_ARABIC_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")

_PROPOSAL_CUE_RE = re.compile(
    r"建议|提议|要不要|要不|是不是|可不可以|能不能|可以考虑|不妨|估一下|先按[^。；！？\n]{0,16}估|"
    r"可能|也许|猜测|假设|草案|备选|待确认|还没定|未定|未批准|尚未批准|待评审|[?？]|"
    r"\b(?:suggest|propose|perhaps|maybe)\b",
    re.I,
)
_FINAL_CONFIRM_CUE_RE = re.compile(
    r"最终(?:确认|决定|定为|改为|改成)|正式(?:确认|批准|定为|取消|作废|恢复|暂停)|"
    r"(?:就定|定为|定下|改为|改成|调整为|变更为|拍板|批准|作废|取消|暂缓|暂停|恢复执行)",
    re.I,
)
_REPLACE_CUE_RE = re.compile(
    r"改为|改成|调整为|变更为|取代|替代|换为|换成|改回|调回|切换为|切换到|从[^，。；\n]{1,20}改",
    re.I,
)
_NEGATED_CHANGE_RE = re.compile(
    r"(?<![要是不是能否可改换调买用])(?:不|没|未|别|勿|无需|不用)(?:再|要|准备|打算)?(?:改|换|调|变更|调整|采用|买|用|恢复|取消|暂停)"
)
_NEGATION_TOKENS_RE = re.compile(
    r"不(?:得|再|能|用|可|准|许|允许|改|变|是|会|要|必|含|包括|超过|低于|高于|少于|多于)?|"
    r"没(?:有|过|通过)?|未(?:过|通过|获|见|经|满|达|定|批)?|非|无(?:需|须|法|效)?|别|勿|禁止|严禁|不得|除外|例外|除非"
)
_CONDITION_TOKENS_RE = re.compile(
    r"如果|假如|若|前提|只有|除非|方可|才(?:能|可|会)|仅限|只限|仅在|只在|仅适用|只适用|再议|复议|待[^，。；\n]{1,20}后|超(?:过)?[^，。；\n]{1,16}仍需"
)
_STRICT_QUALIFIER_SOURCE_RE = re.compile(
    r"仅限|只限|仅适用|只适用|仅在|只在|再议|复议|方可|前提是|须[^，。；\n]{1,20}(?:方可|才能|才可)|"
    r"保留[^，。；\n]{1,12}|留[^，。；\n]{1,12}位|超(?:过)?\s*[\d零一二两三四五六七八九十百千万]+[^，。；\n]{0,16}(?:仍需|必须|须)"
)
_RELATIVE_TIME_ONLY_RE = re.compile(
    r"(?:本周|这周|下周|上周|今天|明天|后天|下个月|下月|月底|年底|周[一二三四五六日天]|礼拜[一二三四五六日天])"
)
_ABSOLUTE_DATE_IN_TEXT_RE = re.compile(
    r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?|\d{1,2}\s*月\s*\d{1,2}\s*[日号起]"
)
_TOPIC_CUTOFF_RE = re.compile(
    r"另一家|另一个客户|另一个项目|另一项目|别的客户|别的项目|其他客户|其他项目|换个话题|下一个议题|下一项"
)
_PRONOUN_INHERIT_RE = re.compile(
    r"那(?:台数|数量|边|个|套|批|项)?|还是|仍按|继续按|原方案|上次定"
)
_FIRST_PERSON_PROMISE_RE = re.compile(r"(?:^|[，。；\s])(?:我|我们|咱们)(?:来|负责|下周|明天|今天|本周|安排|跟进|处理|提交)")
_ASSIGNMENT_REQUEST_ONLY_RE = re.compile(r"请[^，。；\n]{1,16}(?:看看|看一下|评估|跟进|安排|确认|核对)")
_PARTY_CAMP_LABELS = frozenset({"我方", "对方", "甲方", "乙方", "客户方", "供应商方", "our_side", "other_side"})
_GENERIC_MEETING_TITLES = frozenset({"周会", "例会", "晨会", "夕会", "复盘会", "讨论会", "新建会议", "未命名会议", "日常例会", "综合例会"})

_UNIT_ALIASES: dict[str, str] = {
    "台": "台",
    "套": "套",
    "个": "个",
    "节点": "节点",
    "副本": "副本",
    "个副本": "副本",
    "只读副本": "副本",
    "元": "元",
    "万元": "万元",
    "万": "万元",
    "rmb": "元",
    "%": "%",
    "％": "%",
    "mg/l": "毫克每升",
    "毫克/升": "毫克每升",
    "毫克每升": "毫克每升",
    "ug/l": "微克每升",
    "μg/l": "微克每升",
    "微克/升": "微克每升",
    "微克每升": "微克每升",
    "g/l": "克每升",
    "克/升": "克每升",
    "克每升": "克每升",
    "兆": "兆",
    "mbps": "兆",
    "mb/s": "兆",
    "天": "天",
    "日": "天",
    "周": "周",
    "月": "月",
    "个月": "月",
    "小时": "小时",
    "点": "点",
    "ms": "毫秒",
    "毫秒": "毫秒",
    "s": "秒",
    "秒": "秒",
}

_UNIT_DIMENSIONS: dict[str, str] = {
    "台": "equipment_count",
    "套": "equipment_count",
    "节点": "equipment_count",
    "副本": "replica_count",
    "元": "currency",
    "万元": "currency",
    "%": "ratio",
    "毫克每升": "concentration",
    "微克每升": "concentration",
    "克每升": "concentration",
    "兆": "bandwidth",
    "天": "duration",
    "周": "duration",
    "月": "duration",
    "小时": "duration",
    "点": "clock_hour",
    "毫秒": "duration",
    "秒": "duration",
}

_SCOPE_ALIASES: dict[str, str] = {
    "production": "production",
    "prod": "production",
    "生产": "production",
    "生产环境": "production",
    "线上": "production",
    "线上环境": "production",
    "正式环境": "production",
    "testing": "testing",
    "test": "testing",
    "sandbox": "testing",
    "沙箱": "testing",
    "沙箱环境": "testing",
    "沙箱压测": "testing",
    "staging": "staging",
    "测试": "testing",
    "测试环境": "testing",
    "预发": "staging",
    "预发环境": "staging",
    "dev": "development",
    "development": "development",
    "开发": "development",
    "开发环境": "development",
    "general": "general",
    "all": "general",
    "all_orders": "general",
    "all_groups": "general",
    "全部": "general",
    "全部订单": "general",
    "所有": "general",
    "所有订单": "general",
    "全量": "general",
    "通用": "general",
}

_CANONICAL_ASPECT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "equipment_quantity": (
        "equipment_quantity", "server_count", "server_quantity", "machine_count",
        "host_count", "node_count", "device_count", "equipment_count", "unit_count",
        "box_quantity", "appliance_sets",
        "服务器数量", "服务器台数", "机器数量", "机器台数", "设备数量", "设备台数",
        "主机数量", "节点数量", "节点数", "采购台数", "部署台数", "生产数量", "台数",
        "采集箱数量", "密码机套数", "备机套数",
    ),
    "replica_count": (
        "replica_count", "db_replica_num", "db_replica_count", "replica_num",
        "replicas", "readonly_replicas", "副本数", "副本数量", "只读副本", "主从副本", "数据库副本",
    ),
    "expansion_capacity": (
        "expansion_capacity", "capacity_headroom", "expansion_slot", "scale_out_slot",
        "扩容位", "扩容要求", "扩容空间", "预留扩容", "扩容余量",
    ),
    "review_policy": (
        "review_policy", "approval_policy", "audit_policy", "audit_mode", "review_mode", "approval_mode",
        "审核规则", "审核方式", "审批规则", "审批方式", "复核规则", "自动审核", "人工复核", "订单审核", "放行规则",
    ),
    "acceptance_rule": (
        "acceptance_rule", "acceptance_criteria", "acceptance_standard", "handover_rule",
        "验收规则", "验收标准", "验收要求", "交验规则", "交验标准", "样机验收", "试制机交验",
    ),
    "required_documents": (
        "required_documents", "acceptance_documents", "handover_documents",
        "交验材料", "验收材料", "随附单据", "必备材料", "抽检材料",
    ),
    "maintenance_rule": (
        "maintenance_rule", "repair_rule", "maintenance_requirement", "service_rule",
        "维修规则", "维修要求", "维修标准", "维保要求", "检修规则", "检修要求",
    ),
    "warranty_months": (
        "warranty_months", "warranty_period", "warranty_duration",
        "质保期", "质保月数", "维保期", "质保年限",
    ),
    "retention_days": (
        "retention_days", "log_retention_days", "log_retention",
        "保留天数", "日志保留期", "日志保留天数", "日志清理周期",
    ),
    "snapshot_days": (
        "snapshot_days", "snapshot_retention_days", "snapshot_retention",
        "快照保留期", "快照天数", "快照清理周期",
    ),
    "bandwidth_mbps": (
        "bandwidth_mbps", "dr_bandwidth", "bandwidth_limit",
        "专线带宽", "带宽限速", "限速带宽", "灾备带宽",
    ),
    "time_window": (
        "time_window", "cutover_window", "batch_window", "maintenance_window",
        "割接窗口", "批处理窗口", "变更窗口", "执行时段",
    ),
    "procurement_status": (
        "procurement_status", "purchase_plan", "procurement_plan", "purchase_decision",
        "采购决定", "采购方案", "采购计划", "采购状态", "设备采购", "采购",
    ),
    "delivery_schedule": (
        "delivery_schedule", "release_schedule", "schedule", "deadline", "eta", "timeline",
        "排期", "交付排期", "交付时间", "上线时间", "计划时间", "期限", "交付周期",
    ),
    "deployment_progress": (
        "deployment_progress", "delivery_progress", "implementation_progress",
        "交付进度", "部署进度", "实施进度", "到货状态", "部署状态",
    ),
    "budget_amount": (
        "budget_amount", "contract_amount", "quote_amount", "price", "cost_limit",
        "预算金额", "合同金额", "报价金额", "金额", "报价", "预算", "费用上限",
    ),
    "interface_schedule": (
        "interface_schedule", "api_schedule", "integration_schedule",
        "接口排期", "接口时间", "联调排期", "接口进度",
    ),
}

_ACTION_GROUPS: dict[str, tuple[str, ...]] = {
    "acceptance": ("验收", "交验", "核验", "抽检", "签字放行", "acceptance", "handover"),
    "maintenance": ("维修", "维保", "检修", "抢修", "返修", "售后通道", "repair", "maintenance"),
    "procurement": ("采购", "购买", "下单", "买", "招标", "货款", "打款", "procurement", "purchase"),
    "deployment": ("部署", "上线", "实施", "扩容", "排期", "到货", "割接", "初始化", "deploy", "rollout", "cutover"),
    "review": ("审核", "复核", "审批", "自动审核", "人工复核", "自动放行", "audit", "review"),
}

_SUBSCOPE_FAMILIES: dict[str, dict[str, tuple[str, ...]]] = {
    "network_site": {
        "dr_site": ("dr_site", "disaster_recovery", "灾备站", "灾备中心", "灾备专线", "异地灾备", "容灾站", "灾备"),
        "core_network": ("core_network", "backbone", "核心网", "生产核心网", "主干网", "主站点"),
    },
    "group_tier": {
        "pilot_group_a": ("pilot_group_a", "pilot_customer", "pilot_a", "甲区试点组", "甲区试点", "试点组", "试点客户", "甲区"),
        "regular_group_b": ("regular_group_b", "regular_customer", "regular_b", "乙区常规组", "乙区常规", "常规组", "常规客户", "乙区"),
    },
    "settlement_channel": {
        "order_settlement": ("order_settlement", "订单结算", "标准订单"),
        "refund_settlement": ("refund_settlement", "退货结算", "退款结算", "退货单", "退款单", "售后退单"),
    },
    "db_workload": {
        "analytics": ("analytics", "reporting", "报表分析库", "报表库", "分析库"),
        "oltp_core": ("oltp_core", "核心库"),
    },
    "phase_batch": {
        "batch_1": ("batch_1", "phase_1", "一期", "第一批", "首批"),
        "batch_2": ("batch_2", "phase_2", "二期", "第二批"),
    },
    "product_stage": {
        "prototype": ("prototype", "样机", "试制机", "工程样机"),
        "mass_production": ("mass_production", "量产机", "量产批"),
    },
}


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


@lru_cache(maxsize=8192)
def _alnum_key(value: str) -> str:
    return "".join(ch for ch in folded(str(value or "")) if ch.isalnum())


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_cn_int(token: str) -> int | None:
    if not token:
        return None
    if all(ch in _CN_DIGITS for ch in token):
        if len(token) == 1:
            return _CN_DIGITS[token]
        return int("".join(str(_CN_DIGITS[ch]) for ch in token))
    total = 0
    section = 0
    number = 0
    has_digit = False
    for ch in token:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            has_digit = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if not has_digit and unit == 10:
                number = 1
            section += number * unit
            number = 0
            has_digit = False
        elif ch == "万":
            section = (section + number) * 10000
            total += section
            section = 0
            number = 0
            has_digit = False
        else:
            return None
    return total + section + number


def _extract_numeric_tokens(text: str) -> set[str]:
    norm = folded(text or "")
    out = set(_ARABIC_NUM_RE.findall(norm))
    for match in _CN_NUMERAL_RE.findall(norm):
        if "点" in match:
            whole, frac = match.split("点", 1)
            if frac and all(ch in _CN_DIGITS for ch in frac):
                iv = _parse_cn_int(whole) if whole else 0
                if iv is not None:
                    out.add(f"{iv}.{''.join(str(_CN_DIGITS[c]) for c in frac)}")
        else:
            iv = _parse_cn_int(match)
            if iv is not None:
                out.add(str(iv))
                if match.endswith("万") and len(match) > 1:
                    prefix = _parse_cn_int(match[:-1])
                    if prefix is not None:
                        out.add(str(prefix))
    return out


@lru_cache(maxsize=4096)
def normalize_unit(unit: str) -> str:
    cleaned = folded(_clean_text(unit))
    if not cleaned:
        return ""
    return _UNIT_ALIASES.get(cleaned, cleaned)


def units_comparable(left_unit: str, right_unit: str) -> bool:
    """Verify unit/dimension compatibility before comparing numerical assertions (§5.1)."""
    lu = normalize_unit(left_unit)
    ru = normalize_unit(right_unit)
    if not lu or not ru:
        return lu == ru
    if lu == ru:
        return True
    ld = _UNIT_DIMENSIONS.get(lu)
    rd = _UNIT_DIMENSIONS.get(ru)
    return bool(ld and ld == rd)


@lru_cache(maxsize=4096)
def normalize_scope(scope: str) -> str:
    """Normalize known environment/universal scope tokens while preserving specific client/batch scopes."""
    cleaned = _clean_text(scope)
    if not cleaned:
        return ""
    key = folded(cleaned)
    return _SCOPE_ALIASES.get(key, cleaned)


@lru_cache(maxsize=8192)
def _snake_slug(raw: str) -> str:
    norm = unicodedata.normalize("NFKC", str(raw or "")).strip()
    norm = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", norm)
    norm = re.sub(r"[\s\-./:：、，,]+", "_", norm.casefold())
    norm = re.sub(r"[^a-z0-9_\u4e00-\u9fff]", "", norm)
    norm = re.sub(r"_+", "_", norm).strip("_")
    return norm[:64]


_SYNONYM_TO_CANONICAL_ASPECT: dict[str, str] = {}
for _canon, _syns in _CANONICAL_ASPECT_SYNONYMS.items():
    for _syn in _syns:
        _SYNONYM_TO_CANONICAL_ASPECT[_snake_slug(_syn)] = _canon
        _SYNONYM_TO_CANONICAL_ASPECT[_alnum_key(_syn)] = _canon


def normalize_aspect_key(
    raw_key: str,
    *,
    existing_keys: Sequence[str] = (),
    unit: str = "",
    value: str = "",
) -> str:
    """Normalize `aspect_key` to prevent cross-meeting free-key drift (F3, §10.1, M42).

    Priority:
    1. Exact or canonical match against `existing_keys` from the active catalog / issue.
    2. Generic ambiguous keys (`quantity` / `count` / `数量`) disambiguated via `unit` / `value`.
    3. Built-in canonical aspect dictionary.
    4. Deterministic sanitized slug fallback.
    """
    slug = _snake_slug(raw_key)
    alnum = _alnum_key(raw_key)
    if not slug and not alnum:
        raise ValueError("aspect_key must contain letters, digits, or Chinese characters")

    norm_unit = normalize_unit(unit)
    combined_val = f"{value} {unit}"

    # Generic count/quantity disambiguation using unit
    generic_quantity_keys = {"quantity", "count", "num", "number", "数量", "数目", "数值"}
    inferred_canonical = _SYNONYM_TO_CANONICAL_ASPECT.get(slug) or _SYNONYM_TO_CANONICAL_ASPECT.get(alnum)
    if slug in generic_quantity_keys or alnum in generic_quantity_keys:
        if norm_unit == "副本" or "副本" in combined_val:
            inferred_canonical = "replica_count"
        elif norm_unit in {"台", "套", "节点"} or re.search(r"\d+\s*[台套]|[零一二两三四五六七八九十]+\s*[台套]", combined_val):
            inferred_canonical = "equipment_quantity"
        elif norm_unit in {"元", "万元"} or "万元" in combined_val or "元" in combined_val:
            inferred_canonical = "budget_amount"
        elif norm_unit == "兆" or "兆" in combined_val:
            inferred_canonical = "bandwidth_mbps"

    # 1. Reuse existing catalog aspect keys first whenever canonically equivalent
    for existing in existing_keys:
        ex_clean = _clean_text(existing)
        if not ex_clean:
            continue
        ex_slug = _snake_slug(ex_clean)
        ex_alnum = _alnum_key(ex_clean)
        if ex_slug == slug or (ex_alnum and ex_alnum == alnum):
            return ex_clean
        ex_canon = _SYNONYM_TO_CANONICAL_ASPECT.get(ex_slug) or _SYNONYM_TO_CANONICAL_ASPECT.get(ex_alnum) or ex_slug
        if inferred_canonical and ex_canon == inferred_canonical:
            return ex_clean

    if inferred_canonical:
        return inferred_canonical
    return slug or alnum


@lru_cache(maxsize=4096)
def _detect_actions(text: str) -> frozenset[str]:
    norm = folded(text or "")
    matched: set[str] = set()
    for group, keywords in _ACTION_GROUPS.items():
        if any(kw in norm for kw in keywords):
            matched.add(group)
    return frozenset(matched)


@lru_cache(maxsize=4096)
def _detect_subscope_families(text: str) -> tuple[tuple[str, frozenset[str]], ...]:
    norm = folded(text or "")
    if not norm:
        return ()
    out: list[tuple[str, frozenset[str]]] = []
    for family, tags_map in _SUBSCOPE_FAMILIES.items():
        matched_tags = frozenset(
            tag for tag, cues in tags_map.items()
            if any(cue in norm for cue in cues)
        )
        if matched_tags:
            out.append((family, matched_tags))
    if "订单" in norm and "退货" not in norm and "退款" not in norm:
        if not any(f == "settlement_channel" for f, _ in out):
            out.append(("settlement_channel", frozenset({"order_settlement"})))
    return tuple(out)


def _detect_environments(text: str) -> set[str]:
    norm = folded(text or "")
    envs: set[str] = set()
    if any(k in norm for k in ("生产环境", "生产服务器", "生产机器", "线上环境", "线上机器", "生产按", "生产定", "生产改", "生产数量", "生产网关", "生产快照", "生产批处理")):
        envs.add("production")
    elif "生产" in norm and "测试" not in norm and "沙箱" not in norm and "不是生产" not in norm:
        envs.add("production")
    if (
        any(k in norm for k in ("测试环境", "测试服务器", "测试机", "测试按", "测试定", "测试数量", "沙箱", "沙箱压测"))
        or ("测试" in norm and "压测" not in norm and "测试通过" not in norm and "测试未通过" not in norm and "测试没过" not in norm)
    ):
        envs.add("testing")
    if any(k in norm for k in ("预发环境", "预发")):
        envs.add("staging")
    if any(k in norm for k in ("开发环境",)):
        envs.add("development")
    return envs


# ---------------------------------------------------------------------------
# Temporal Semantics Helper (§3.4)
# ---------------------------------------------------------------------------

_DEFAULT_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class ParsedTime:
    instant: datetime
    date_part: date
    is_date_only: bool


def parse_time_point(raw: str | None, *, end_of_day_if_date: bool = False) -> ParsedTime | None:
    """Parse ISO-8601 date or timestamp while tracking date-only precision (§3.4)."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        d = date.fromisoformat(text)
        if end_of_day_if_date:
            dt = datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=_DEFAULT_TZ)
        else:
            dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=_DEFAULT_TZ)
        return ParsedTime(instant=dt, date_part=d, is_date_only=True)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_DEFAULT_TZ)
    return ParsedTime(instant=dt, date_part=dt.date(), is_date_only=False)


# ---------------------------------------------------------------------------
# Fixed-Slot Domain Models (Immutable, Pure, JSON-Serializable)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Qualifier:
    role: str
    text: str
    evidence_ids: tuple[str, ...] = ()
    applies_scope: str = ""
    effective_from: str | None = None
    effective_to: str | None = None
    trigger_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "role": self.role,
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
        }
        if self.applies_scope:
            out["applies_scope"] = self.applies_scope
        if self.effective_from is not None:
            out["effective_from"] = self.effective_from
        if self.effective_to is not None:
            out["effective_to"] = self.effective_to
        if self.trigger_key:
            out["trigger_key"] = self.trigger_key
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Qualifier:
        return cls(
            role=str(data.get("role") or "requirement"),
            text=_clean_text(str(data.get("text") or "")),
            evidence_ids=tuple(str(x) for x in data.get("evidence_ids", ())),
            applies_scope=normalize_scope(str(data.get("applies_scope") or "")),
            effective_from=data.get("effective_from"),
            effective_to=data.get("effective_to"),
            trigger_key=str(data.get("trigger_key") or ""),
        )


@dataclass(frozen=True)
class FactChange:
    relation: Relation
    target: str | None = None
    aspect_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "relation": self.relation,
            "target": self.target,
            "aspect_key": self.aspect_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FactChange:
        rel = str(data.get("relation") or "add")
        if rel not in RELATIONS:
            raise ValueError(f"Unsupported relation: {rel}")
        return cls(
            relation=rel,  # type: ignore[arg-type]
            target=str(data["target"]) if data.get("target") is not None else None,
            aspect_key=str(data.get("aspect_key") or ""),
        )


@dataclass(frozen=True)
class PrecursorHint:
    """Out-of-order import precursor descriptor (§6.2, M02)."""

    value: str = ""
    numeric_value: float | int | None = None
    unit: str = ""
    scope: str = ""
    aspect_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "numeric_value": self.numeric_value,
            "unit": self.unit,
            "scope": self.scope,
            "aspect_key": self.aspect_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrecursorHint:
        return cls(
            value=_clean_text(str(data.get("value") or "")),
            numeric_value=data.get("numeric_value"),
            unit=normalize_unit(str(data.get("unit") or "")),
            scope=normalize_scope(str(data.get("scope") or "")),
            aspect_key=str(data.get("aspect_key") or ""),
        )


@dataclass(frozen=True)
class WorkItemFields:
    """Structured work-item progress slots (§3.2, §6.4, M01, M29)."""

    deliverable: str = ""
    batch: str = ""
    assignee: str = ""
    promisor: str = ""
    attribution_basis: str = ""
    speaker_verified: bool = False
    single_track_or_import: bool = False
    due_at: str | None = None
    dependencies: tuple[str, ...] = ()
    stage: str = "assigned"
    completion_evidence_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliverable": self.deliverable,
            "batch": self.batch,
            "assignee": self.assignee,
            "promisor": self.promisor,
            "attribution_basis": self.attribution_basis,
            "speaker_verified": self.speaker_verified,
            "single_track_or_import": self.single_track_or_import,
            "due_at": self.due_at,
            "dependencies": list(self.dependencies),
            "stage": self.stage,
            "completion_evidence_ids": list(self.completion_evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkItemFields:
        return cls(
            deliverable=_clean_text(str(data.get("deliverable") or "")),
            batch=_clean_text(str(data.get("batch") or "")),
            assignee=_clean_text(str(data.get("assignee") or "")),
            promisor=_clean_text(str(data.get("promisor") or "")),
            attribution_basis=_clean_text(str(data.get("attribution_basis") or "")),
            speaker_verified=bool(data.get("speaker_verified", False)),
            single_track_or_import=bool(data.get("single_track_or_import", False)),
            due_at=data.get("due_at"),
            dependencies=tuple(str(x) for x in data.get("dependencies", ())),
            stage=str(data.get("stage") or "assigned"),
            completion_evidence_ids=tuple(str(x) for x in data.get("completion_evidence_ids", ())),
        )


@dataclass(frozen=True)
class EvidenceRef:
    ref: str
    meeting_id: str
    segment_id: str
    revision: int = 1
    event_seq: int = 0
    quote: str = ""
    quote_hash: str = ""
    offset: int = 0
    length: int = 0
    speaker: str | None = None
    summary_anchor: str | None = None

    def __post_init__(self) -> None:
        if self.quote and not self.quote_hash:
            object.__setattr__(self, "quote_hash", _sha256_hex(self.quote))
        if self.quote and self.length == 0:
            object.__setattr__(self, "length", len(self.quote))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "meeting_id": self.meeting_id,
            "segment_id": self.segment_id,
            "revision": self.revision,
            "event_seq": self.event_seq,
            "quote_hash": self.quote_hash or (_sha256_hex(self.quote) if self.quote else ""),
            "offset": self.offset,
            "length": self.length or len(self.quote),
        }
        if self.quote:
            out["quote"] = self.quote
        if self.speaker is not None:
            out["speaker"] = self.speaker
        if self.summary_anchor is not None:
            out["summary_anchor"] = self.summary_anchor
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceRef:
        quote = str(data.get("quote") or "")
        return cls(
            ref=str(data.get("ref") or "q1"),
            meeting_id=str(data.get("meeting_id") or ""),
            segment_id=str(data.get("segment_id") or ""),
            revision=int(data.get("revision", 1)),
            event_seq=int(data.get("event_seq", 0)),
            quote=quote,
            quote_hash=str(data.get("quote_hash") or (_sha256_hex(quote) if quote else "")),
            offset=int(data.get("offset", 0)),
            length=int(data.get("length", len(quote))),
            speaker=data.get("speaker"),
            summary_anchor=data.get("summary_anchor"),
        )


@dataclass(frozen=True)
class MemoryFact:
    """Fixed-slot V3.1 fact contract (§10.1, F3). Zero free-form `fields` dict."""

    id: str
    project_id: str
    initiative_id: str
    issue_id: str
    aspect_key: str
    value: str
    kind: FactKind = "decision"
    modality: Modality = "confirmed"
    scope: str = ""
    numeric_value: float | int | None = None
    unit: str = ""
    qualifiers: tuple[Qualifier, ...] = ()
    changes: tuple[FactChange, ...] = ()
    reason: str = ""
    occurred_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    known_at: str | None = None
    time_source: str = "session_clock"
    time_precision: TimePrecision = "second"
    time_trusted: bool = True
    has_explicit_effective_window: bool = False
    source_root: str = ""
    evidence: tuple[EvidenceRef, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    schema_version: int = SCHEMA_VERSION_V11
    writer_pipeline: int = WRITER_PIPELINE_V11
    subject: str = ""
    aliases: tuple[str, ...] = ()
    origin: Literal["learned", "manual", "corrected"] = "learned"
    pinned: bool = False
    asserted_at: float = 0.0
    recipient_id: str | None = None
    grant_id: str | None = None
    conditions_complete: bool = True
    inherit_qualifiers_from: str | None = None
    pending_precursor: PrecursorHint | None = None
    proposed_intent: str = ""
    work_item: WorkItemFields | None = None
    is_exception: bool = False
    status: str = "active"
    issue_id_explicit: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "project_id": self.project_id,
            "initiative_id": self.initiative_id,
            "issue_id": self.issue_id,
            "schema_version": self.schema_version,
            "writer_pipeline": self.writer_pipeline,
            "kind": self.kind,
            "modality": self.modality,
            "scope": self.scope,
            "aspect_key": self.aspect_key,
            "value": self.value,
            "numeric_value": self.numeric_value,
            "unit": self.unit,
            "qualifiers": [q.to_dict() for q in self.qualifiers],
            "changes": [c.to_dict() for c in self.changes],
            "reason": self.reason,
            "occurred_at": self.occurred_at,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "known_at": self.known_at,
            "time_source": self.time_source,
            "time_precision": self.time_precision,
            "time_trusted": self.time_trusted,
            "has_explicit_effective_window": self.has_explicit_effective_window,
            "source_root": self.source_root,
            "evidence": [e.to_dict() for e in self.evidence],
            "evidence_ids": list(self.evidence_ids),
            "subject": self.subject,
            "aliases": list(self.aliases),
            "origin": self.origin,
            "pinned": self.pinned,
            "asserted_at": self.asserted_at,
            "recipient_id": self.recipient_id,
            "grant_id": self.grant_id,
            "conditions_complete": self.conditions_complete,
            "inherit_qualifiers_from": self.inherit_qualifiers_from,
            "proposed_intent": self.proposed_intent,
            "is_exception": self.is_exception,
            "status": self.status,
        }
        if self.pending_precursor is not None:
            out["pending_precursor"] = self.pending_precursor.to_dict()
        if self.work_item is not None:
            out["work_item"] = self.work_item.to_dict()
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MemoryFact:
        if "fields" in data:
            raise ValueError("Free-form `fields` dict is forbidden in V3.1 fixed-slot MemoryFact")
        return cls(
            id=str(data["id"]),
            project_id=str(data["project_id"]),
            initiative_id=str(data.get("initiative_id") or ""),
            issue_id=str(data["issue_id"]),
            schema_version=int(data.get("schema_version", SCHEMA_VERSION_V11)),
            writer_pipeline=int(data.get("writer_pipeline", WRITER_PIPELINE_V11)),
            kind=data.get("kind", "decision"),
            modality=data.get("modality", "confirmed"),
            scope=normalize_scope(str(data.get("scope") or "")),
            aspect_key=str(data["aspect_key"]),
            value=_clean_text(str(data.get("value") or "")),
            numeric_value=data.get("numeric_value"),
            unit=normalize_unit(str(data.get("unit") or "")),
            qualifiers=tuple(Qualifier.from_dict(q) for q in data.get("qualifiers", ())),
            changes=tuple(FactChange.from_dict(c) for c in data.get("changes", ())),
            reason=_clean_text(str(data.get("reason") or "")),
            occurred_at=data.get("occurred_at"),
            effective_from=data.get("effective_from"),
            effective_to=data.get("effective_to"),
            known_at=data.get("known_at"),
            time_source=str(data.get("time_source") or "session_clock"),
            time_precision=data.get("time_precision", "second"),
            time_trusted=bool(data.get("time_trusted", True)),
            has_explicit_effective_window=bool(data.get("has_explicit_effective_window", False)),
            source_root=str(data.get("source_root") or ""),
            evidence=tuple(EvidenceRef.from_dict(e) for e in data.get("evidence", ())),
            evidence_ids=tuple(str(x) for x in data.get("evidence_ids", ())),
            subject=_clean_text(str(data.get("subject") or "")),
            aliases=tuple(_clean_text(str(a)) for a in data.get("aliases", ()) if _clean_text(str(a))),
            origin=data.get("origin", "learned"),
            pinned=bool(data.get("pinned", False)),
            asserted_at=float(data.get("asserted_at", 0.0)),
            recipient_id=data.get("recipient_id"),
            grant_id=data.get("grant_id"),
            conditions_complete=bool(data.get("conditions_complete", True)) and bool(data.get("chapter_complete", True)),
            inherit_qualifiers_from=data.get("inherit_qualifiers_from"),
            pending_precursor=(
                PrecursorHint.from_dict(data["pending_precursor"])
                if isinstance(data.get("pending_precursor"), Mapping)
                else None
            ),
            proposed_intent=str(data.get("proposed_intent") or ""),
            work_item=(
                WorkItemFields.from_dict(data["work_item"])
                if isinstance(data.get("work_item"), Mapping)
                else None
            ),
            is_exception=bool(data.get("is_exception", False)),
            status=str(data.get("status") or "active"),
        )


@dataclass(frozen=True)
class InvalidationTombstone:
    """Prose-free invalidation/retirement marker preventing old-value resurrection (§6.2, §9.4, M21)."""

    issue_id: str
    aspect_key: str = ""
    scope: str = ""
    retired_version_ids: tuple[str, ...] = ()
    successor_removed: bool = False
    reason: Literal["forgotten", "superseded_successor_deleted", "revoked", "permission_revoked"] = "forgotten"
    invalidated_at: str | None = None
    grant_epoch: int = 0
    meeting_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "aspect_key": self.aspect_key,
            "scope": self.scope,
            "retired_version_ids": list(self.retired_version_ids),
            "successor_removed": self.successor_removed,
            "reason": self.reason,
            "invalidated_at": self.invalidated_at,
            "grant_epoch": self.grant_epoch,
            "meeting_id": self.meeting_id,
        }


@dataclass(frozen=True)
class NegativeBinding:
    """Scoped user 'wrong_link' ('记错了') exclusion without permanently banning homophone clients (§5.3, M15, M43)."""

    binding_id: str
    project_id: str
    feature_key: str
    wrong_target_id: str
    scope: str = ""
    source_version: int = 1
    meeting_id: str | None = None
    segment_id: str | None = None
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "project_id": self.project_id,
            "feature_key": self.feature_key,
            "wrong_target_id": self.wrong_target_id,
            "scope": self.scope,
            "source_version": self.source_version,
            "meeting_id": self.meeting_id,
            "segment_id": self.segment_id,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# Strict Pydantic V11 Extraction Schemas & Two-Layer Isolated Parser (F3, M42)
# ---------------------------------------------------------------------------

class V11QualifierDraft(Contract):
    role: Literal[
        "requirement", "condition", "prerequisite", "exception",
        "risk", "reconsideration", "scope", "scope_note", "deadline", "condition_met",
    ] = "requirement"
    text: str = Field(min_length=2, max_length=240)
    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=DIRECT_MAX_EVIDENCE)
    applies_scope: str = Field(default="", max_length=120)
    effective_from: str | None = None
    effective_to: str | None = None
    trigger_key: str = Field(default="", max_length=64)


class V11ChangeDraft(Contract):
    relation: Literal["add", "supplement", "replace", "suspend", "revoke", "resume"] = "add"
    target: str | None = Field(default=None, max_length=120)
    aspect_key: str = Field(default="", max_length=80)


class V11PrecursorHintDraft(Contract):
    value: str = Field(default="", max_length=120)
    numeric_value: float | int | None = None
    unit: str = Field(default="", max_length=32)
    scope: str = Field(default="", max_length=120)
    aspect_key: str = Field(default="", max_length=80)


class V11WorkItemDraft(Contract):
    deliverable: str = Field(default="", max_length=160)
    batch: str = Field(default="", max_length=80)
    assignee: str = Field(default="", max_length=80)
    promisor: str = Field(default="", max_length=80)
    attribution_basis: str = Field(default="", max_length=160)
    due_at: str | None = None
    dependencies: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=6)
    stage: Literal[
        "assigned", "promised", "ordered", "arrived", "scheduled",
        "deployed", "accepted", "reopened", "cancelled",
    ] = "assigned"
    completion_evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=DIRECT_MAX_EVIDENCE)


class V11FactDraft(Contract):
    kind: Literal["decision", "work_item", "action_item", "rule", "term", "verification"] = "decision"
    modality: Literal["proposed", "confirmed", "qualified", "progress"]
    subject: str = Field(min_length=2, max_length=80)
    initiative: str = Field(default="", max_length=80)
    initiative_id: str = Field(default="", max_length=80)
    issue_id: str = Field(default="", max_length=120)
    scope: str = Field(default="", max_length=120)
    aspect_key: str = Field(min_length=2, max_length=80)
    value: str = Field(min_length=1, max_length=300)
    numeric_value: float | int | None = None
    unit: str = Field(default="", max_length=24)
    qualifiers: list[V11QualifierDraft] = Field(default_factory=list, max_length=8)
    changes: list[V11ChangeDraft] = Field(default_factory=list, max_length=4)
    reason: str = Field(default="", max_length=240)
    effective_from: str | None = None
    effective_to: str | None = None
    aliases: list[Annotated[str, Field(min_length=2, max_length=80)]] = Field(default_factory=list, max_length=6)
    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=DIRECT_MAX_EVIDENCE)
    inherit_qualifiers_from: str | None = Field(default=None, max_length=64)
    pending_precursor: V11PrecursorHintDraft | None = None
    work_item: V11WorkItemDraft | None = None
    is_exception: bool = False


class V11ExtractionEnvelope(Contract):
    entries: list[Any] = Field(max_length=16)


V11_EXTRACTION_SYSTEM = """你是 Vera 的跨会事项与记忆提炼员（v11 固定槽位契约）。
仅根据本场带编号的定稿发言（以及明确标注的人工修订）提取跨会议有核对价值的事实，输出符合 JSON Schema 的 {"entries": [...]}。
严禁输出自由字典 fields；每条必须使用固定槽位：kind, modality(proposed/confirmed/qualified/progress), subject, scope, aspect_key, value, numeric_value, unit, qualifiers[], changes[], reason, effective_from, effective_to, evidence_ids[]。
若随附了本轮历史目录（ref 如 c1, c2），aspect_key 必须优先复用目录中同一属性的规范键；目录仅用于对齐 changes.target，严禁把目录中的历史值当作本场发言依据。
保留所有关键限定条件、例外、前提与否定范围到 qualifiers，每个限定单独绑定本场 evidence_ids。提议或反问必须标为 proposed，风险/压测结果标为 qualified，到货/排期/部署等进展标为 progress。"""


@dataclass(frozen=True)
class StrippedRelation:
    index: int
    raw_relation: str
    raw_target: str | None
    raw_aspect_key: str
    reason: str


@dataclass(frozen=True)
class FactParseOutcome:
    fact: MemoryFact | None
    status: Literal["accepted", "rejected"]
    reject_code: str | None = None
    stripped_changes: tuple[StrippedRelation, ...] = ()
    issues: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ContextTargetBinding:
    """Short-lived local mapping from per-request `local_ref` (e.g. 'c1') to internal version (§4.3)."""

    local_ref: str
    project_id: str
    initiative_id: str
    issue_id: str
    target_version_id: str
    target_pipeline: int
    subject: str
    aspect_key: str
    scope: str
    value: str
    numeric_value: float | int | None = None
    unit: str = ""
    qualifiers_text: tuple[str, ...] = ()
    grant_epoch: int | str = 1
    recipient_id: str | None = None
    target_current: bool = True


def _normalize_segment_record(seg_key: int | str, raw_seg: Mapping[str, Any] | str) -> dict[str, Any]:
    if isinstance(raw_seg, str):
        return {
            "segment_id": f"s{seg_key}",
            "text": raw_seg,
            "offset": 0,
            "revision": 1,
            "event_seq": int(seg_key) if str(seg_key).isdigit() else 0,
            "speaker": None,
            "speaker_verified": False,
        }
    text = str(raw_seg.get("text") if "text" in raw_seg else raw_seg.get("quote", ""))
    return {
        "segment_id": str(raw_seg.get("segment_id") or f"s{seg_key}"),
        "text": text,
        "offset": int(raw_seg.get("offset", 0)),
        "revision": int(raw_seg.get("revision", 1)),
        "event_seq": int(raw_seg.get("event_seq", int(seg_key) if str(seg_key).isdigit() else 0)),
        "speaker": raw_seg.get("speaker"),
        "speaker_verified": bool(raw_seg.get("speaker_verified", False)),
        "summary_anchor": raw_seg.get("summary_anchor"),
        "transcript_disputed": bool(raw_seg.get("transcript_disputed", False)),
    }


def _qualifier_supported_by_quotes(qual: V11QualifierDraft, quote_text: str) -> bool:
    q_clean = _clean_text(qual.text)
    if len(_alnum_key(q_clean)) < 2:
        return False
    # Every number in the qualifier must appear in its cited quotes
    q_nums = _extract_numeric_tokens(q_clean)
    if q_nums and not q_nums.issubset(_extract_numeric_tokens(quote_text)):
        return False
    # Negation polarity check: if source has negation and qualifier drops it (or vice versa on short clauses)
    q_alnum = _alnum_key(q_clean)
    src_alnum = _alnum_key(quote_text)
    if q_alnum in src_alnum:
        return True
    # Check character bigram overlap >= 40% to catch corrupted/hallucinated qualifier text
    if len(q_alnum) >= 2:
        q_bigrams = {q_alnum[i:i + 2] for i in range(len(q_alnum) - 1)}
        src_bigrams = {src_alnum[i:i + 2] for i in range(max(0, len(src_alnum) - 1))}
        if not q_bigrams or len(q_bigrams & src_bigrams) / len(q_bigrams) < 0.4:
            return False
    return True


def _value_grounded_in_quotes(
    draft: V11FactDraft,
    joined_quotes: str,
    context_map: Mapping[str, ContextTargetBinding],
) -> tuple[bool, str | None]:
    """Ensure model did not copy historical catalog values as current-meeting quotes (M42)."""
    quote_nums = _extract_numeric_tokens(joined_quotes)
    val_nums = set(_extract_numeric_tokens(draft.value))
    if draft.numeric_value is not None:
        num_str = str(int(draft.numeric_value)) if isinstance(draft.numeric_value, float) and draft.numeric_value.is_integer() else str(draft.numeric_value)
        val_nums.add(num_str)

    if val_nums and not val_nums.issubset(quote_nums):
        catalog_nums: set[str] = set()
        for binding in context_map.values():
            catalog_nums |= _extract_numeric_tokens(binding.value)
            if binding.numeric_value is not None:
                catalog_nums.add(str(binding.numeric_value))
        if val_nums & catalog_nums:
            return False, "catalog_value_as_quote"
        return False, "quantity_not_in_quotes"

    val_alnum = _alnum_key(draft.value)
    src_alnum = _alnum_key(joined_quotes)
    if not val_nums and val_alnum:
        # Check if literal value was lifted from catalog without any token overlap in current quotes
        in_quotes = val_alnum in src_alnum or (
            len(val_alnum) >= 2
            and bool(
                {val_alnum[i:i + 2] for i in range(len(val_alnum) - 1)}
                & {src_alnum[i:i + 2] for i in range(max(0, len(src_alnum) - 1))}
            )
        )
        if not in_quotes:
            for binding in context_map.values():
                b_alnum = _alnum_key(binding.value)
                if b_alnum and (val_alnum == b_alnum or val_alnum in b_alnum):
                    return False, "catalog_value_as_quote"
            return False, "value_not_in_quotes"
    return True, None


def _is_negated_value_claim(draft: V11FactDraft, joined_quotes: str) -> bool:
    """Reject a `confirmed` change claim when the quote explicitly negates changing to that value (M03)."""
    if draft.modality != "confirmed":
        return False
    norm_q = folded(joined_quotes)
    if not _NEGATED_CHANGE_RE.search(norm_q):
        return False
    # e.g., "不改三台了" while model claims value="三台" as confirmed replacement
    val_clean = folded(_clean_text(draft.value))
    for m in re.finditer(
        r"(?<![要是不是能否可改换调买用])(?:不|没|未|别|勿|无需|不用)(?:再|要|准备|打算)?(?:改|换|调|变更|调整|采用|买|用)([^，。；！？\n]{1,16})",
        norm_q,
    ):
        tail = m.group(1)
        if (val_clean and val_clean in tail) or (
            draft.numeric_value is not None
            and str(int(draft.numeric_value) if isinstance(draft.numeric_value, float) and draft.numeric_value.is_integer() else draft.numeric_value)
            in _extract_numeric_tokens(tail)
        ):
            return True
    return False


def parse_v11_candidates(
    raw_payload: Mapping[str, Any],
    segments: Mapping[int | str, Mapping[str, Any] | str],
    *,
    project_id: str,
    meeting_id: str,
    source_root: str,
    context_map: Mapping[str, ContextTargetBinding] | None = None,
    existing_aspect_keys: Sequence[str] = (),
    initiative_id: str = "",
    issue_id_prefix: str = "",
    occurred_at: str | None = None,
    known_at: str | None = None,
    time_source: str = "session_clock",
    time_precision: TimePrecision = "second",
    time_trusted: bool = True,
    current_grant_epoch: int | str | None = None,
    chapter_complete: bool = True,
    single_track_or_import: bool = False,
    recipient_id: str | None = None,
    grant_id: str | None = None,
) -> list[FactParseOutcome]:
    """Parse V11 model extraction envelope with entry-level + relation-level isolation (F3, §10.1, M42).

    - Entry-level isolation: malformed items, free-form `fields`, credential leaks, catalog-as-quote
      hallucinations, negated proposals masquerading as `confirmed`, or corrupted/dropped qualifiers on
      affirmative conclusions reject ONLY that entry.
    - Relation-level isolation: unknown/expired/incompatible `changes.target` or disallowed relation
      for a modality strips ONLY that bad relation while keeping the independently grounded fact.
    """
    payload_dict = dict(raw_payload)
    if "facts" in payload_dict and "entries" not in payload_dict:
        payload_dict = {**{k: v for k, v in payload_dict.items() if k != "facts"}, "entries": payload_dict["facts"]}
    envelope = V11ExtractionEnvelope.model_validate(payload_dict)

    cmap = dict(context_map or {})
    catalog_keys = list(dict.fromkeys([
        *existing_aspect_keys,
        *(b.aspect_key for b in cmap.values() if b.aspect_key),
    ]))
    norm_segments: dict[int, dict[str, Any]] = {}
    for k, v in segments.items():
        if isinstance(k, int):
            idx = k
        elif str(k).isdigit():
            idx = int(str(k))
        elif str(k).startswith("s") and str(k)[1:].isdigit():
            idx = int(str(k)[1:])
        else:
            continue
        norm_segments[idx] = _normalize_segment_record(idx, v)

    outcomes: list[FactParseOutcome] = []
    for index, raw_item in enumerate(envelope.entries):
        if not isinstance(raw_item, Mapping):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="invalid_item_type",
                issues=({"field": f"entries.{index}", "code": "invalid_type"},),
            ))
            continue

        if "fields" in raw_item:
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="free_fields_dict_forbidden",
                issues=({"field": f"entries.{index}.fields", "code": "extra_forbidden"},),
            ))
            continue

        # Pre-check raw qualifiers so corrupted qualifier entries on affirmative claims fail entry-level
        raw_modality = str(raw_item.get("modality") or "")
        raw_qualifiers = raw_item.get("qualifiers", [])
        if not isinstance(raw_qualifiers, list):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="corrupted_qualifiers",
                issues=({"field": f"entries.{index}.qualifiers", "code": "invalid_qualifiers"},),
            ))
            continue

        # Isolate malformed raw `changes` entries before V11FactDraft validation so bad relation
        # shape triggers relation-level isolation rather than killing a valid fact!
        raw_changes_input = raw_item.get("changes", [])
        valid_change_dicts: list[dict[str, Any]] = []
        stripped_relations: list[StrippedRelation] = []
        if isinstance(raw_changes_input, list):
            for c_idx, raw_c in enumerate(raw_changes_input):
                if not isinstance(raw_c, Mapping):
                    stripped_relations.append(StrippedRelation(
                        index=c_idx, raw_relation="", raw_target=None, raw_aspect_key="", reason="malformed_change",
                    ))
                    continue
                rel_val = str(raw_c.get("relation") or "add")
                if raw_c.get("target") == "":
                    tgt_val = None
                else:
                    tgt_val = str(raw_c["target"]) if raw_c.get("target") is not None else None
                asp_val = str(raw_c.get("aspect_key") or "")
                if rel_val not in RELATIONS or set(raw_c.keys()) - {"relation", "target", "aspect_key"}:
                    stripped_relations.append(StrippedRelation(
                        index=c_idx,
                        raw_relation=rel_val,
                        raw_target=tgt_val,
                        raw_aspect_key=asp_val,
                        reason="unknown_relation",
                    ))
                    continue
                valid_change_dicts.append({
                    "relation": rel_val,
                    "target": tgt_val,
                    "aspect_key": asp_val,
                })
        else:
            stripped_relations.append(StrippedRelation(
                index=0, raw_relation="", raw_target=None, raw_aspect_key="", reason="malformed_changes_list",
            ))

        cleaned_item = {**raw_item, "changes": valid_change_dicts}
        try:
            draft = V11FactDraft.model_validate(cleaned_item)
        except ValidationError as exc:
            err_issues = tuple(
                {**issue, "field": f"entries.{index}.{issue['field']}"}
                for issue in issues_for(exc)
            )
            reject_code = "corrupted_qualifiers" if any("qualifiers" in str(e["loc"]) for e in exc.errors()) else "schema_validation_failed"
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code=reject_code,
                issues=err_issues,
            ))
            continue

        # 1. Verify primary evidence IDs exist and are not disputed
        dedup_ev_ids = list(dict.fromkeys(draft.evidence_ids))
        if any(eid not in norm_segments for eid in dedup_ev_ids):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="quote_id_not_found",
                issues=({"field": f"entries.{index}.evidence_ids", "code": "quote_id_not_found"},),
            ))
            continue
        if any(norm_segments[eid].get("transcript_disputed") for eid in dedup_ev_ids):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="disputed_segment_evidence",
                issues=({"field": f"entries.{index}.evidence_ids", "code": "invalid_segment_state"},),
            ))
            continue

        # 2. Verify all qualifiers and their own evidence bindings (never publish affirmative claim with broken qualifiers!)
        built_qualifiers: list[Qualifier] = []
        all_cited_ids: list[int] = list(dedup_ev_ids)
        qualifier_corrupted = False
        for q_draft in draft.qualifiers:
            q_eids = list(dict.fromkeys(q_draft.evidence_ids))
            if not q_eids or any(eid not in norm_segments or norm_segments[eid].get("transcript_disputed") for eid in q_eids):
                qualifier_corrupted = True
                break
            q_quotes_joined = " ".join(norm_segments[eid]["text"] for eid in q_eids)
            if not _qualifier_supported_by_quotes(q_draft, q_quotes_joined):
                qualifier_corrupted = True
                break
            for eid in q_eids:
                if eid not in all_cited_ids:
                    all_cited_ids.append(eid)
            built_qualifiers.append(Qualifier(
                role=q_draft.role,
                text=_clean_text(q_draft.text),
                evidence_ids=tuple(f"q{eid}" for eid in q_eids),
                applies_scope=normalize_scope(q_draft.applies_scope),
                effective_from=q_draft.effective_from,
                effective_to=q_draft.effective_to,
                trigger_key=_snake_slug(q_draft.trigger_key) if q_draft.trigger_key else "",
            ))
        if qualifier_corrupted:
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="corrupted_qualifiers",
                issues=({"field": f"entries.{index}.qualifiers", "code": "unsupported_qualifier"},),
            ))
            continue

        joined_quotes = "。".join(norm_segments[eid]["text"] for eid in all_cited_ids)

        # 3. Credential instruction gate
        if contains_credential_instruction(
            draft.subject, draft.value, draft.scope, draft.reason,
            *(q.text for q in built_qualifiers),
            joined_quotes,
        ):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="credential_instruction",
                issues=({"field": f"entries.{index}", "code": "credential_instruction"},),
            ))
            continue

        # 4. Grounding check: block historical catalog values disguised as current-meeting quotes (M42)
        grounded_ok, ground_err = _value_grounded_in_quotes(draft, joined_quotes, cmap)
        if not grounded_ok:
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code=ground_err or "ungrounded_value",
                issues=({"field": f"entries.{index}.value", "code": ground_err or "ungrounded_value"},),
            ))
            continue

        # 5. Modality vs Speech-Act Verification (§3.2, §3.3, M03)
        if _is_negated_value_claim(draft, joined_quotes):
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="negated_change_misclassified",
                issues=({"field": f"entries.{index}.modality", "code": "negated_change"},),
            ))
            continue

        effective_modality: Modality = draft.modality
        if effective_modality == "confirmed":
            if _PROPOSAL_CUE_RE.search(joined_quotes) and not _FINAL_CONFIRM_CUE_RE.search(joined_quotes):
                outcomes.append(FactParseOutcome(
                    fact=None,
                    status="rejected",
                    reject_code="proposal_marked_confirmed",
                    issues=({"field": f"entries.{index}.modality", "code": "tentative_quote"},),
                ))
                continue
            # Check dropped strict prerequisite / condition on affirmative decision (§4.4, M04, M42)
            qual_combined = " ".join([draft.scope, draft.value, *(q.text for q in built_qualifiers)])
            if missing_prerequisite(qual_combined, draft.scope, joined_quotes):
                outcomes.append(FactParseOutcome(
                    fact=None,
                    status="rejected",
                    reject_code="missing_prerequisite_qualifier",
                    issues=({"field": f"entries.{index}.qualifiers", "code": "missing_prerequisite"},),
                ))
                continue
            if (
                _STRICT_QUALIFIER_SOURCE_RE.search(joined_quotes)
                and not built_qualifiers
                and not draft.scope
                and not _STRICT_QUALIFIER_SOURCE_RE.search(draft.value)
            ):
                outcomes.append(FactParseOutcome(
                    fact=None,
                    status="rejected",
                    reject_code="dropped_strict_qualifier",
                    issues=({"field": f"entries.{index}.qualifiers", "code": "dropped_qualifier"},),
                ))
                continue

        # 6. Canonicalize aspect_key (F3, §10.1, M42)
        try:
            canonical_aspect = normalize_aspect_key(
                draft.aspect_key,
                existing_keys=catalog_keys,
                unit=draft.unit,
                value=draft.value,
            )
        except ValueError:
            outcomes.append(FactParseOutcome(
                fact=None,
                status="rejected",
                reject_code="invalid_aspect_key",
                issues=({"field": f"entries.{index}.aspect_key", "code": "invalid_aspect_key"},),
            ))
            continue

        norm_scope = normalize_scope(draft.scope)
        resolved_initiative = _clean_text(draft.initiative_id or draft.initiative or initiative_id)

        # 7. Relation-Level Isolation (F3, §3.3, §10.1, M42)
        resolved_changes: list[FactChange] = []
        proposed_intent = ""
        aligned_binding_issue_id = ""
        for c_idx, chg in enumerate(draft.changes):
            rel = chg.relation
            raw_tgt = chg.target
            chg_aspect = (
                normalize_aspect_key(chg.aspect_key, existing_keys=[canonical_aspect, *catalog_keys], unit=draft.unit, value=draft.value)
                if _clean_text(chg.aspect_key)
                else canonical_aspect
            )

            # Check if raw_tgt aligns to a valid same-project/same-aspect catalog item for issue_id linkage
            cand_binding = cmap.get(raw_tgt) if raw_tgt else None
            if (
                cand_binding is not None
                and cand_binding.project_id == project_id
                and cand_binding.target_current
                and (current_grant_epoch is None or cand_binding.grant_epoch == current_grant_epoch)
                and (not resolved_initiative or not cand_binding.initiative_id or resolved_initiative == cand_binding.initiative_id)
                and normalize_aspect_key(
                    cand_binding.aspect_key, existing_keys=[canonical_aspect, *catalog_keys], unit=cand_binding.unit, value=cand_binding.value
                ) == canonical_aspect
            ):
                aligned_binding_issue_id = aligned_binding_issue_id or cand_binding.issue_id
                if not resolved_initiative and cand_binding.initiative_id:
                    resolved_initiative = cand_binding.initiative_id

            # §3.3: Proposals with "cancel"/"resume"/"replace" stay proposals and cannot mutate active state!
            if effective_modality == "proposed" and rel in {"replace", "suspend", "revoke", "resume"}:
                proposed_intent = proposed_intent or rel
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="proposal_cannot_mutate_state",
                ))
                continue

            # §3.3: Risks (qualified) and progress events (progress) do not automatically alter confirmed decisions
            if effective_modality in {"qualified", "progress"} and rel in {"replace", "suspend", "revoke", "resume"}:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason=f"{effective_modality}_cannot_{rel}",
                ))
                continue

            if rel == "add" and raw_tgt is None:
                resolved_changes.append(FactChange(relation="add", target=None, aspect_key=chg_aspect))
                continue

            if raw_tgt is None:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=None,
                    raw_aspect_key=chg.aspect_key,
                    reason="missing_relation_target",
                ))
                continue

            binding = cmap.get(raw_tgt)
            if binding is None:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="unknown_local_target",
                ))
                continue

            if current_grant_epoch is not None and binding.grant_epoch != current_grant_epoch:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="stale_mapping_epoch",
                ))
                continue

            if not binding.target_current:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="stale_precursor_version",
                ))
                continue

            if binding.project_id != project_id or (
                resolved_initiative and binding.initiative_id and resolved_initiative != binding.initiative_id
            ):
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="incompatible_target_initiative",
                ))
                continue

            binding_canon_aspect = normalize_aspect_key(
                binding.aspect_key, existing_keys=[canonical_aspect, *catalog_keys], unit=binding.unit, value=binding.value
            )
            if rel in {"replace", "suspend", "revoke", "resume"} and binding_canon_aspect != canonical_aspect:
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="incompatible_target_aspect",
                ))
                continue

            binding_scope = normalize_scope(binding.scope)
            if (
                rel in {"replace", "suspend", "revoke", "resume"}
                and norm_scope
                and binding_scope
                and norm_scope != binding_scope
                and not (draft.is_exception and binding_scope == "general")
            ):
                stripped_relations.append(StrippedRelation(
                    index=c_idx,
                    raw_relation=rel,
                    raw_target=raw_tgt,
                    raw_aspect_key=chg.aspect_key,
                    reason="incompatible_target_scope",
                ))
                continue

            if not resolved_initiative and binding.initiative_id:
                resolved_initiative = binding.initiative_id

            resolved_changes.append(FactChange(
                relation=rel,
                target=binding.target_version_id,
                aspect_key=canonical_aspect,
            ))

        # Verify inherit_qualifiers_from against context_map too (relation-level isolation)
        resolved_inherit_from: str | None = None
        if draft.inherit_qualifiers_from:
            inh_binding = cmap.get(draft.inherit_qualifiers_from)
            if inh_binding and inh_binding.project_id == project_id and inh_binding.target_current:
                resolved_inherit_from = inh_binding.target_version_id

        # 8. Temporal & Untrusted-Time Relative Date Guard (§3.4, F5, M44)
        explicit_eff_window = False
        eff_from = draft.effective_from
        eff_to = draft.effective_to
        if eff_from is not None:
            if _ABSOLUTE_DATE_IN_TEXT_RE.search(joined_quotes) or eff_from in joined_quotes:
                explicit_eff_window = True
            elif not time_trusted:
                # Untrusted meeting date + relative wording ("下周") must NEVER compute absolute dates!
                eff_from = None
                eff_to = None
        elif time_trusted and occurred_at and effective_modality == "confirmed":
            eff_from = occurred_at

        eff_occurred_at = occurred_at if time_trusted else None

        # 9. Work-Item Attribution & Single-Track / Import Guardrails (§3.2)
        work_item_obj: WorkItemFields | None = None
        if draft.work_item is not None:
            wi = draft.work_item
            any_speaker_verified = all(norm_segments[eid].get("speaker_verified", False) for eid in dedup_ev_ids)
            promisor = _clean_text(wi.promisor)
            assignee = _clean_text(wi.assignee)
            stage = wi.stage
            if single_track_or_import:
                if promisor in _PARTY_CAMP_LABELS:
                    promisor = ""
                if assignee in _PARTY_CAMP_LABELS:
                    assignee = ""
            if (not any_speaker_verified or single_track_or_import) and _FIRST_PERSON_PROMISE_RE.search(joined_quotes):
                promisor = ""
            if _ASSIGNMENT_REQUEST_ONLY_RE.search(joined_quotes) and stage == "promised" and not promisor:
                stage = "assigned"
            due_at = wi.due_at
            if due_at and not time_trusted and _RELATIVE_TIME_ONLY_RE.search(joined_quotes) and not _ABSOLUTE_DATE_IN_TEXT_RE.search(joined_quotes):
                due_at = None
            comp_eids = tuple(f"q{eid}" for eid in wi.completion_evidence_ids if eid in norm_segments)
            work_item_obj = WorkItemFields(
                deliverable=_clean_text(wi.deliverable),
                batch=_clean_text(wi.batch),
                assignee=assignee,
                promisor=promisor,
                attribution_basis=_clean_text(wi.attribution_basis),
                speaker_verified=any_speaker_verified and not single_track_or_import,
                single_track_or_import=single_track_or_import,
                due_at=due_at,
                dependencies=tuple(_clean_text(d) for d in wi.dependencies if _clean_text(d)),
                stage=stage,
                completion_evidence_ids=comp_eids,
            )

        # 10. Issue ID & Evidence References
        explicit_or_bound_issue_id = _clean_text(draft.issue_id) or aligned_binding_issue_id
        if not explicit_or_bound_issue_id:
            # Reuse bound target's issue_id if a valid change resolved to one
            for rc in resolved_changes:
                for b in cmap.values():
                    if b.target_version_id == rc.target and b.issue_id:
                        explicit_or_bound_issue_id = b.issue_id
                        break
                if explicit_or_bound_issue_id:
                    break
        if explicit_or_bound_issue_id:
            resolved_issue_id = explicit_or_bound_issue_id
        else:
            prefix = issue_id_prefix or resolved_initiative or "unassigned"
            subj_slug = _snake_slug(draft.subject) or "item"
            resolved_issue_id = f"{_snake_slug(prefix)}-{subj_slug}-{canonical_aspect}"

        ev_refs: list[EvidenceRef] = []
        for eid in all_cited_ids:
            seg = norm_segments[eid]
            q_text = seg["text"]
            ev_refs.append(EvidenceRef(
                ref=f"q{eid}",
                meeting_id=meeting_id,
                segment_id=seg["segment_id"],
                revision=seg["revision"],
                event_seq=seg["event_seq"],
                quote=q_text,
                quote_hash=_sha256_hex(q_text),
                offset=int(seg.get("offset", 0)),
                length=len(q_text),
                speaker=seg.get("speaker"),
                summary_anchor=seg.get("summary_anchor"),
            ))

        fact_seed = f"{project_id}:{meeting_id}:{index}:{resolved_issue_id}:{canonical_aspect}:{draft.value}:{','.join(str(e) for e in dedup_ev_ids)}"
        fact_id = f"f-{_sha256_hex(fact_seed)[:16]}"

        precursor_obj = (
            PrecursorHint(
                value=_clean_text(draft.pending_precursor.value),
                numeric_value=draft.pending_precursor.numeric_value,
                unit=normalize_unit(draft.pending_precursor.unit),
                scope=normalize_scope(draft.pending_precursor.scope) or norm_scope,
                aspect_key=(
                    normalize_aspect_key(draft.pending_precursor.aspect_key, existing_keys=[canonical_aspect, *catalog_keys])
                    if _clean_text(draft.pending_precursor.aspect_key)
                    else canonical_aspect
                ),
            )
            if draft.pending_precursor is not None
            else None
        )

        fact = MemoryFact(
            id=fact_id,
            project_id=project_id,
            initiative_id=resolved_initiative,
            issue_id=resolved_issue_id,
            schema_version=SCHEMA_VERSION_V11,
            writer_pipeline=WRITER_PIPELINE_V11,
            kind=draft.kind,
            modality=effective_modality,
            scope=norm_scope,
            aspect_key=canonical_aspect,
            value=_clean_text(draft.value),
            numeric_value=draft.numeric_value,
            unit=normalize_unit(draft.unit),
            qualifiers=tuple(built_qualifiers),
            changes=tuple(resolved_changes),
            reason=_clean_text(draft.reason),
            occurred_at=eff_occurred_at,
            effective_from=eff_from,
            effective_to=eff_to,
            known_at=known_at,
            time_source=time_source,
            time_precision=time_precision if time_trusted else "unknown",
            time_trusted=time_trusted,
            has_explicit_effective_window=explicit_eff_window,
            source_root=source_root,
            evidence=tuple(ev_refs),
            evidence_ids=tuple(f"q{eid}" for eid in dedup_ev_ids),
            subject=_clean_text(draft.subject),
            aliases=tuple(_clean_text(a) for a in draft.aliases if _clean_text(a) and _clean_text(a) in joined_quotes),
            origin="learned",
            recipient_id=recipient_id,
            grant_id=grant_id,
            conditions_complete=chapter_complete,
            inherit_qualifiers_from=resolved_inherit_from,
            pending_precursor=precursor_obj,
            proposed_intent=proposed_intent,
            work_item=work_item_obj,
            is_exception=draft.is_exception or any(q.role == "exception" for q in built_qualifiers),
            issue_id_explicit=bool(explicit_or_bound_issue_id),
        )
        outcomes.append(FactParseOutcome(
            fact=fact,
            status="accepted",
            reject_code=None,
            stripped_changes=tuple(stripped_relations),
            issues=(),
        ))

    return outcomes


# ---------------------------------------------------------------------------
# Chinese Meeting Disambiguation & Candidate Selection (§05, M06-M08, M43)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LookupTarget:
    target_id: str
    project_id: str
    initiative_id: str
    initiative_name: str
    issue_id: str = ""
    subject: str = ""
    aspect_key: str = ""
    scope: str = ""
    action: str = ""
    confirmed_aliases: tuple[str, ...] = ()
    business_codes: tuple[str, ...] = ()
    equipment_models: tuple[str, ...] = ()
    unit: str = ""
    value: str = ""
    numeric_value: float | int | None = None
    qualifiers: tuple[Qualifier, ...] = ()
    modality: Modality = "confirmed"
    writer_pipeline: int = WRITER_PIPELINE_V11
    target_version_id: str = ""
    last_active_at: str | None = None
    known_at: str | None = None
    recipient_ids: tuple[str, ...] = ()
    excluded: bool = False
    source_version: int = 1

    def __post_init__(self) -> None:
        if not self.business_codes and self.qualifiers:
            inferred_codes: list[str] = []
            for q in self.qualifiers:
                if q.role in {"contract", "business_code", "code", "contract_code"} and _clean_text(q.text):
                    inferred_codes.append(_clean_text(q.text))
            if inferred_codes:
                object.__setattr__(self, "business_codes", tuple(dict.fromkeys(inferred_codes)))
        if not self.equipment_models and self.scope:
            sc_clean = _clean_text(self.scope)
            if re.fullmatch(r"[A-Za-z]{1,8}-\d{2,6}[A-Za-z0-9]*", sc_clean):
                object.__setattr__(self, "equipment_models", (sc_clean,))


@dataclass(frozen=True)
class TopicTurn:
    segment_id: str
    text: str
    timestamp_seconds: float = 0.0
    speaker: str | None = None


@dataclass(frozen=True)
class CandidateHit:
    target: LookupTarget
    level: MatchLevel
    initiative_level: MatchLevel
    issue_level: MatchLevel
    score: int
    match_reasons: tuple[str, ...]
    inherited_from_segment_id: str | None = None


@dataclass(frozen=True)
class ExcludedCandidate:
    target_id: str
    initiative_id: str
    issue_id: str
    exclude_reason: str


@dataclass(frozen=True)
class CandidateSelectionResult:
    level: MatchLevel
    initiative_id: str | None
    matched: tuple[CandidateHit, ...]
    excluded: tuple[ExcludedCandidate, ...]
    mixed_initiatives: tuple[str, ...] = ()
    cutoff_reason: str | None = None
    initiative_level: MatchLevel = "meeting_only"


_LEVEL_RANK: dict[MatchLevel, int] = {"meeting_only": 0, "probable": 1, "exact": 2}


def _min_match_level(left: MatchLevel, right: MatchLevel) -> MatchLevel:
    return left if _LEVEL_RANK[left] <= _LEVEL_RANK[right] else right


def _contains_token(haystack_folded: str, needle: str) -> bool:
    n = folded(_clean_text(needle))
    if len(n) < 2:
        return False
    if n.isascii():
        return re.search(r"(?<![a-z0-9_-])" + re.escape(n) + r"(?![a-z0-9_-])", haystack_folded) is not None
    return n in haystack_folded


def _extract_cjk_ngrams(text: str, min_len: int = 2, max_len: int = 4) -> set[str]:
    runs = re.findall(r"[\u4e00-\u9fff]{2,12}", text)
    grams: set[str] = set()
    for run in runs:
        for size in range(min_len, min(max_len, len(run)) + 1):
            for idx in range(len(run) - size + 1):
                grams.add(run[idx:idx + size])
    return grams


def select_candidates(
    utterance: str,
    targets: Sequence[LookupTarget],
    *,
    project_id: str,
    prior_turns: Sequence[TopicTurn] = (),
    current_timestamp_seconds: float | None = None,
    query_known_at: str | None = None,
    recipient_id: str | None = None,
    negative_bindings: Sequence[NegativeBinding] = (),
    feature_key: str = "",
    segment_id: str | None = None,
    max_lookback_seconds: float = SOFT_CONTEXT_WINDOW_SECONDS,
) -> CandidateSelectionResult:
    """Chinese disambiguation pipeline (§05, M06-M08, M43).

    Order of operations:
    1. Access domain, authorization, exclusion, `known_at`, and scoped negative-binding gate.
    2. Exact code / script / confirmed-alias matching vs toneless-pinyin / phonetic-skeleton recall.
    3. Soft-context lookback within continuous topic (<= 5 min), immediately cut off by '另一家',
       new contract, competing initiatives, or environment switch.
    4. Hard exclusion on conflicting initiative, contract code, equipment model, environment, or action.
    5. Separate `(initiative_level, issue_level)` grading, taking `min(initiative_level, issue_level)`.
    """
    text_clean = _clean_text(utterance)
    if not text_clean or text_clean in _GENERIC_MEETING_TITLES:
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=(),
            excluded=(),
            cutoff_reason="generic_or_empty_utterance",
        )

    # If the utterance itself contains a cutoff phrase like "另一家也一样":
    # examine the active clause (if utterance is ONLY or ends with "另一家..." clause without new explicit ID, cut off inheritance!)
    has_switch_cutoff = bool(_TOPIC_CUTOFF_RE.search(text_clean))
    clauses = [c.strip() for c in re.split(r"[，。；！？,;\n]+", text_clean) if c.strip()]
    trailing_switch_only = bool(clauses and _TOPIC_CUTOFF_RE.search(clauses[-1]))
    eval_text = clauses[-1] if (len(clauses) > 1 and trailing_switch_only) else text_clean
    eval_folded = folded(eval_text)

    known_cutoff = parse_time_point(query_known_at, end_of_day_if_date=True)

    # Step 1: Domain, authorization, known_at, and exclusion filtering
    eligible: list[LookupTarget] = []
    excluded: list[ExcludedCandidate] = []
    eff_feature_key = feature_key or _alnum_key(eval_text)[:48]

    for tgt in targets:
        if tgt.project_id != project_id:
            continue
        if tgt.excluded:
            excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "target_excluded"))
            continue
        if recipient_id is not None and tgt.recipient_ids and recipient_id not in tgt.recipient_ids:
            # Unauthorized targets do not enter external candidate statistics (§5.1 step 1)
            continue
        if known_cutoff is not None and tgt.known_at:
            tgt_known = parse_time_point(tgt.known_at)
            if tgt_known is not None and tgt_known.instant > known_cutoff.instant:
                continue
        # Scoped negative binding check (§5.3)
        neg_hit = any(
            nb.project_id == project_id
            and nb.wrong_target_id in {tgt.target_id, tgt.issue_id, tgt.initiative_id}
            and nb.source_version == tgt.source_version
            and (not nb.scope or not tgt.scope or normalize_scope(nb.scope) == normalize_scope(tgt.scope))
            and (
                (segment_id and nb.segment_id == segment_id)
                or (nb.feature_key and nb.feature_key == eff_feature_key)
            )
            for nb in negative_bindings
        )
        if neg_hit:
            excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "negative_feedback_bound"))
            continue
        eligible.append(tgt)

    if not eligible:
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=(),
            excluded=tuple(excluded),
        )

    # Detect explicit initiatives, business codes, environments, sub-scopes, actions, and units in `eval_text`
    utterance_envs = _detect_environments(eval_text)
    utterance_subscopes = dict(_detect_subscope_families(eval_text))
    utterance_actions = _detect_actions(eval_text)
    utterance_cjk_grams = _extract_cjk_ngrams(eval_text, 2, 4)
    utterance_pinyins = set()
    utterance_skeletons = set()
    for gram in utterance_cjk_grams:
        utterance_pinyins.update(toneless_pinyin_variants(gram, max_variants=4))
        utterance_skeletons.update(phonetic_skeleton_variants(gram, max_variants=4))
    # Also support romanized ASCII pinyin tokens in utterance (e.g. "xingqiao")
    for ascii_tok in re.findall(r"[a-zA-Z]{4,24}", eval_folded):
        utterance_pinyins.add(ascii_tok.lower())
        utterance_skeletons.add(_phonetic_syllable_skeleton(ascii_tok.lower()))

    explicit_initiatives_in_utterance: set[str] = set()
    code_matched_initiatives: set[str] = set()
    for tgt in eligible:
        if any(_contains_token(eval_folded, code) for code in tgt.business_codes):
            explicit_initiatives_in_utterance.add(tgt.initiative_id)
            code_matched_initiatives.add(tgt.initiative_id)
        elif _contains_token(eval_folded, tgt.initiative_name) or any(
            _contains_token(eval_folded, alias) for alias in tgt.confirmed_aliases
            if len(_clean_text(alias)) >= 2 and alias == tgt.initiative_name
        ):
            explicit_initiatives_in_utterance.add(tgt.initiative_id)
        else:
            # Check initiative-level confirmed aliases that explicitly name the initiative
            for alias in tgt.confirmed_aliases:
                if _contains_token(eval_folded, alias) and not any(
                    other.initiative_id != tgt.initiative_id and _contains_token(folded(alias), other.initiative_name)
                    for other in eligible
                ):
                    # Verify alias uniquely identifies initiative or subject+initiative
                    owners = {
                        o.initiative_id for o in eligible
                        if alias in o.confirmed_aliases or alias == o.initiative_name
                    }
                    if len(owners) == 1:
                        explicit_initiatives_in_utterance.add(tgt.initiative_id)

    # Mixed multi-project utterance check (M40: "两个项目混讲" -> meeting_only, never attach single project catalog!)
    if len(explicit_initiatives_in_utterance) > 1:
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=(),
            excluded=tuple(excluded),
            mixed_initiatives=tuple(sorted(explicit_initiatives_in_utterance)),
            cutoff_reason="mixed_initiatives_in_utterance",
        )

    if trailing_switch_only and not explicit_initiatives_in_utterance:
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=(),
            excluded=tuple(excluded),
            cutoff_reason="topic_switch_cutoff",
        )

    # Step 3: Soft-context inheritance when current utterance has no explicit initiative
    inherited_initiative: str | None = None
    inherited_env: str = ""
    inherited_subject: str = ""
    inherited_aspect: str = ""
    inherited_seg_id: str | None = None
    inherited_is_immediate_exact = False
    cutoff_reason: str | None = None

    if not explicit_initiatives_in_utterance and not has_switch_cutoff and prior_turns:
        seen_inits: set[str] = set()
        for idx in range(len(prior_turns) - 1, -1, -1):
            turn = prior_turns[idx]
            if (
                current_timestamp_seconds is not None
                and current_timestamp_seconds - turn.timestamp_seconds > max_lookback_seconds
            ):
                cutoff_reason = cutoff_reason or "lookback_window_exceeded"
                break
            if _TOPIC_CUTOFF_RE.search(turn.text):
                cutoff_reason = "prior_topic_switch_cutoff"
                break
            turn_folded = folded(turn.text)
            turn_envs = _detect_environments(turn.text)
            if utterance_envs and turn_envs and not (utterance_envs & turn_envs):
                cutoff_reason = "environment_switch_cutoff"
                break

            turn_inits: set[str] = set()
            matched_turn_tgt: LookupTarget | None = None
            for tgt in eligible:
                if _contains_token(turn_folded, tgt.initiative_name) or any(
                    _contains_token(turn_folded, code) for code in tgt.business_codes
                ):
                    turn_inits.add(tgt.initiative_id)
                    if matched_turn_tgt is None or (_contains_token(turn_folded, tgt.subject) if tgt.subject else False):
                        matched_turn_tgt = tgt

            if len(turn_inits) > 1:
                cutoff_reason = "ambiguous_multi_initiative_context"
                break
            if len(turn_inits) == 1:
                found_init = next(iter(turn_inits))
                seen_inits.add(found_init)
                if len(seen_inits) > 1:
                    inherited_initiative = None
                    cutoff_reason = "competing_prior_initiatives"
                    break
                if inherited_initiative is None:
                    inherited_initiative = found_init
                    inherited_seg_id = turn.segment_id
                    if len(turn_envs) == 1:
                        inherited_env = next(iter(turn_envs))
                    if matched_turn_tgt is not None:
                        if matched_turn_tgt.subject and _contains_token(turn_folded, matched_turn_tgt.subject):
                            inherited_subject = matched_turn_tgt.subject
                        inherited_aspect = matched_turn_tgt.aspect_key
                    delta_s = (
                        (current_timestamp_seconds - turn.timestamp_seconds)
                        if current_timestamp_seconds is not None
                        else (len(prior_turns) - 1 - idx) * 15.0
                    )
                    # §5.2 & M08: Immediate turn + pronoun/aspect continuity & unique referent -> exact;
                    # distant project mention alone -> probable!
                    has_continuity_cue = bool(
                        _PRONOUN_INHERIT_RE.search(eval_text)
                        or _extract_numeric_tokens(eval_text)
                    )
                    same_env_ok = not utterance_envs or not inherited_env or (inherited_env in utterance_envs)
                    inherited_is_immediate_exact = bool(
                        idx == len(prior_turns) - 1
                        and delta_s <= IMMEDIATE_TURN_CONTINUITY_SECONDS
                        and has_continuity_cue
                        and same_env_ok
                        and (inherited_subject or inherited_aspect or inherited_env)
                    )
                    break

    # Pre-count homophone/subject collisions across eligible targets for uniqueness verification
    pinyin_init_owners: dict[str, set[str]] = {}
    skel_init_owners: dict[str, set[str]] = {}
    init_subject_models: dict[tuple[str, str], set[str]] = {}
    for tgt in eligible:
        for py in toneless_pinyin_variants(tgt.initiative_name, max_variants=4):
            pinyin_init_owners.setdefault(py, set()).add(tgt.initiative_id)
        for sk in phonetic_skeleton_variants(tgt.initiative_name, max_variants=4):
            skel_init_owners.setdefault(sk, set()).add(tgt.initiative_id)
        if tgt.equipment_models:
            key = (tgt.initiative_id, tgt.aspect_key)
            init_subject_models.setdefault(key, set()).update(tgt.equipment_models)

    hits: list[CandidateHit] = []
    for tgt in eligible:
        # Step 4: Hard exclusions on explicit conflicts (§5.1 step 4, §5.2, M06)
        if explicit_initiatives_in_utterance and tgt.initiative_id not in explicit_initiatives_in_utterance:
            excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "initiative_conflict"))
            continue

        # Conflicting explicit business code belonging to another target
        other_codes_mentioned = [
            code
            for other in eligible
            if other.target_id != tgt.target_id and other.business_codes
            for code in other.business_codes
            if code not in tgt.business_codes and _contains_token(eval_folded, code)
        ]
        if other_codes_mentioned:
            excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "business_code_conflict"))
            continue

        # Conflicting explicit environment scope (e.g. production vs testing)
        tgt_scope = normalize_scope(tgt.scope)
        if utterance_envs and tgt_scope in {"production", "testing", "staging", "development"}:
            if tgt_scope not in utterance_envs:
                excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "environment_conflict"))
                continue

        # Non-environment sub-scope hard exclusion (M28: e.g. dr_site vs core_network, pilot_group_a vs regular_group_b,
        # refund_settlement vs order_settlement, analytics vs core OLTP)
        if tgt_scope and tgt_scope != "general" and utterance_subscopes:
            tgt_subscope_map = dict(_detect_subscope_families(f"{tgt_scope} {tgt.issue_id}"))
            subscope_clash = any(
                bool(tgt_subscope_map.get(fam)) and not (u_tags & tgt_subscope_map[fam])
                for fam, u_tags in utterance_subscopes.items()
            )
            if subscope_clash:
                excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "subscope_conflict"))
                continue

        # Conflicting explicit equipment model
        if tgt.equipment_models:
            other_models = {
                m
                for other in eligible
                if other.initiative_id == tgt.initiative_id and other.target_id != tgt.target_id
                for m in other.equipment_models
                if m not in tgt.equipment_models and _contains_token(eval_folded, m)
            }
            if other_models and not any(_contains_token(eval_folded, m) for m in tgt.equipment_models):
                excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "equipment_model_conflict"))
                continue

        # Conflicting business action (M06: 青杉样机维修 vs 青杉样机验收 -> hard exclude!)
        tgt_actions = _detect_actions(f"{tgt.action} {tgt.aspect_key} {tgt.subject} {tgt.issue_id}")
        if utterance_actions and tgt_actions and not (utterance_actions & tgt_actions):
            # Disjoint incompatible actions (e.g. maintenance vs acceptance, or procurement vs maintenance)
            excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "action_conflict"))
            continue

        # Unit incompatibility check (§5.1 step 4)
        if tgt.unit:
            for u_cand in ("万元", "毫克每升", "微克每升", "%", "台", "套"):
                if u_cand in eval_folded and not units_comparable(u_cand, tgt.unit):
                    # Only exclude if utterance mentions numbers bound to that incompatible unit and not target's unit
                    if re.search(r"[\d零一二两三四五六七八九十百千万]+\s*" + re.escape(u_cand), eval_folded) and tgt.unit not in eval_folded:
                        excluded.append(ExcludedCandidate(tgt.target_id, tgt.initiative_id, tgt.issue_id, "unit_conflict"))
                        tgt = None  # type: ignore[assignment]
                        break
            if tgt is None:
                continue

        # Step 2 & 5: Evaluate Initiative Match Level
        reasons: list[str] = []
        score = 0
        init_level: MatchLevel = "meeting_only"
        inherited_from: str | None = None

        code_hit = any(_contains_token(eval_folded, code) for code in tgt.business_codes)
        name_hit = _contains_token(eval_folded, tgt.initiative_name)
        alias_init_hit = any(
            _contains_token(eval_folded, alias)
            for alias in tgt.confirmed_aliases
            if len({o.initiative_id for o in eligible if alias in o.confirmed_aliases or alias == o.initiative_name}) == 1
        )

        if code_hit:
            init_level = "exact"
            score += 40
            reasons.append("unique_business_code")
        elif name_hit:
            # Check if another target has the EXACT same script name in this domain without disambiguating scope/code
            same_script_inits = {o.initiative_id for o in eligible if folded(o.initiative_name) == folded(tgt.initiative_name)}
            if len(same_script_inits) == 1:
                init_level = "exact"
                score += 30
                reasons.append("exact_initiative_name")
            else:
                init_level = "probable"
                score += 15
                reasons.append("ambiguous_same_name_initiative")
        elif alias_init_hit:
            init_level = "exact"
            score += 26
            reasons.append("confirmed_unique_alias")
        elif inherited_initiative == tgt.initiative_id:
            inherited_from = inherited_seg_id
            if inherited_is_immediate_exact:
                init_level = "exact"
                score += 22
                reasons.append("immediate_turn_anchor_inheritance")
            else:
                init_level = "probable"
                score += 12
                reasons.append("soft_context_project_prior")
        else:
            # Check exact toneless pinyin or ASR near-homophone skeleton (M07 新桥~星桥, M43 同音双客户)
            tgt_pys = set(toneless_pinyin_variants(tgt.initiative_name, max_variants=4))
            tgt_skels = set(phonetic_skeleton_variants(tgt.initiative_name, max_variants=4))
            if len(_clean_text(tgt.initiative_name)) >= 2 and (tgt_pys & utterance_pinyins):
                init_level = "probable"
                score += 10
                reasons.append("pinyin_homophone_candidate")
            elif len(_clean_text(tgt.initiative_name)) >= 2 and (tgt_skels & utterance_skeletons):
                init_level = "probable"
                score += 8
                reasons.append("phonetic_near_homophone")

        if init_level == "meeting_only":
            continue

        # Evaluate Issue / Object / Aspect Match Level separately (§5.1 step 5)
        issue_level: MatchLevel = "meeting_only"
        subj_hit = bool(tgt.subject and _contains_token(eval_folded, tgt.subject))
        alias_subj_hit = any(_contains_token(eval_folded, alias) for alias in tgt.confirmed_aliases)
        model_hit = any(_contains_token(eval_folded, m) for m in tgt.equipment_models)
        action_overlap = bool(utterance_actions and tgt_actions and (utterance_actions & tgt_actions))
        aspect_canon = _SYNONYM_TO_CANONICAL_ASPECT.get(_snake_slug(tgt.aspect_key), tgt.aspect_key)
        # Check if utterance mentions words or comparable units for this aspect
        aspect_syns = _CANONICAL_ASPECT_SYNONYMS.get(aspect_canon, ())
        utter_units_norm = {normalize_unit(u) for u in _UNIT_SCAN_RE.findall(eval_folded)}
        tgt_unit_norm = normalize_unit(tgt.unit)
        unit_aspect_hit = bool(tgt_unit_norm and any(units_comparable(u, tgt_unit_norm) for u in utter_units_norm))
        aspect_hit = (
            any(_contains_token(eval_folded, syn) for syn in aspect_syns if not syn.isascii())
            or unit_aspect_hit
            or (
                aspect_canon == "equipment_quantity"
                and bool(re.search(r"[\d零一二两三四五六七八九十]+\s*[台套]|机器|服务器|主机|台数|扩容|采集箱|密码机|备机", eval_folded))
            )
            or bool(re.search(r"日志|快照|质保|带宽|限速|副本|割接|交验|材料|放行|复核|审批|采集箱", eval_folded))
        )

        def _sibling_compatible(o: LookupTarget) -> bool:
            o_sc = normalize_scope(o.scope)
            if utterance_envs and o_sc in {"production", "testing", "staging", "development"} and o_sc not in utterance_envs:
                return False
            if o_sc and o_sc != "general" and utterance_subscopes:
                o_sub = dict(_detect_subscope_families(f"{o_sc} {o.issue_id}"))
                if any(bool(o_sub.get(fam)) and not (u_tags & o_sub[fam]) for fam, u_tags in utterance_subscopes.items()):
                    return False
            o_act = _detect_actions(f"{o.action} {o.aspect_key} {o.subject} {o.issue_id}")
            if utterance_actions and o_act and not (utterance_actions & o_act):
                return False
            return True

        # Check competing sibling issues/devices within the SAME initiative (§5.1 step 5 & §5.2)
        same_init_siblings = [
            o for o in eligible
            if o.initiative_id == tgt.initiative_id and o.target_id != tgt.target_id and _sibling_compatible(o)
        ]

        if model_hit or (subj_hit and (aspect_hit or action_overlap or code_hit)):
            competing_models = [
                o for o in same_init_siblings
                if not model_hit and o.equipment_models and tgt.equipment_models and set(o.equipment_models) != set(tgt.equipment_models)
            ]
            if competing_models:
                issue_level = "probable"
                score += 8
                reasons.append("multiple_device_models_unconfirmed")
            else:
                issue_level = "exact"
                score += 20
                reasons.append("direct_object_and_aspect")
        elif alias_subj_hit and (action_overlap or aspect_hit or not tgt_actions):
            competing_alias_targets = [
                o for o in same_init_siblings
                if any(_contains_token(eval_folded, a) for a in o.confirmed_aliases)
                or (o.equipment_models and tgt.equipment_models and set(o.equipment_models) != set(tgt.equipment_models))
            ]
            if competing_alias_targets:
                issue_level = "probable"
                score += 10
                reasons.append("alias_with_competing_sibling")
            else:
                issue_level = "exact"
                score += 18
                reasons.append("confirmed_equivalence_alias")
        elif aspect_hit or action_overlap:
            if not same_init_siblings or (
                tgt_scope and tgt_scope in utterance_envs and all(normalize_scope(o.scope) != tgt_scope for o in same_init_siblings)
            ):
                issue_level = "exact"
                score += 14
                reasons.append("unique_scoped_aspect")
            else:
                issue_level = "probable"
                score += 7
                reasons.append("aspect_hit_multiple_siblings")
        elif inherited_from is not None and inherited_is_immediate_exact:
            if (not inherited_env or not tgt_scope or tgt_scope == inherited_env) and (
                not inherited_aspect or tgt.aspect_key == inherited_aspect
            ) and not same_init_siblings:
                issue_level = "exact"
                score += 15
                reasons.append("inherited_object_aspect")
            elif not inherited_aspect or tgt.aspect_key == inherited_aspect:
                issue_level = "exact" if (tgt_scope == inherited_env and tgt_scope) else "probable"
                score += 11
                reasons.append("inherited_scoped_aspect")
        elif code_hit and not same_init_siblings:
            issue_level = "exact"
            score += 12
            reasons.append("unique_issue_under_code")
        else:
            issue_level = "probable"
            score += 4
            reasons.append("initiative_only_match")

        eff_level = _min_match_level(init_level, issue_level)
        hits.append(CandidateHit(
            target=tgt,
            level=eff_level,
            initiative_level=init_level,
            issue_level=issue_level,
            score=score,
            match_reasons=tuple(reasons),
            inherited_from_segment_id=inherited_from,
        ))

    if not hits:
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=(),
            excluded=tuple(excluded),
            cutoff_reason=cutoff_reason,
        )

    # Sort hits: exact > probable, higher score, recent 30d activity tie-breaker (§4.2: never excludes >180d!)
    def _hit_sort_key(h: CandidateHit) -> tuple[int, int, str, str]:
        return (
            _LEVEL_RANK[h.level],
            h.score,
            h.target.last_active_at or "",
            h.target.target_id,
        )

    hits.sort(key=_hit_sort_key, reverse=True)

    exact_inits = {h.target.initiative_id for h in hits if h.initiative_level == "exact"}
    probable_inits = {h.target.initiative_id for h in hits if h.initiative_level in {"exact", "probable"}}

    if len(exact_inits) > 1:
        # Mutually exclusive exact initiatives -> downgrade to meeting_only (§5.1 table)
        downgraded = tuple(
            CandidateHit(
                target=h.target,
                level="meeting_only",
                initiative_level="meeting_only",
                issue_level=h.issue_level,
                score=h.score,
                match_reasons=(*h.match_reasons, "mutually_exclusive_initiatives"),
                inherited_from_segment_id=h.inherited_from_segment_id,
            )
            for h in hits
        )
        return CandidateSelectionResult(
            level="meeting_only",
            initiative_id=None,
            matched=downgraded,
            excluded=tuple(excluded),
            mixed_initiatives=tuple(sorted(exact_inits)),
            cutoff_reason="multiple_mutually_exclusive_targets",
            initiative_level="meeting_only",
        )

    if len(exact_inits) == 1:
        chosen_init = next(iter(exact_inits))
        # Keep only hits from the uniquely identified exact initiative
        filtered_hits = tuple(h for h in hits if h.target.initiative_id == chosen_init)
        best_hit_level: MatchLevel = "exact" if any(h.level == "exact" for h in filtered_hits) else "probable"
        return CandidateSelectionResult(
            level=best_hit_level,
            initiative_id=chosen_init,
            matched=filtered_hits,
            excluded=tuple(excluded),
            cutoff_reason=cutoff_reason,
            initiative_level="exact",
        )

    if len(probable_inits) > 1:
        # Multiple homophone/probable clients (e.g. 星桥 vs 兴桥 with phonetic-only input, M43)
        return CandidateSelectionResult(
            level="probable",
            initiative_id=None,
            matched=tuple(hits),
            excluded=tuple(excluded),
            mixed_initiatives=tuple(sorted(probable_inits)),
            cutoff_reason=cutoff_reason or "homophone_multi_client_tie",
            initiative_level="probable",
        )

    only_prob_init = next(iter(probable_inits)) if len(probable_inits) == 1 else None
    return CandidateSelectionResult(
        level="probable",
        initiative_id=only_prob_init,
        matched=tuple(hits),
        excluded=tuple(excluded),
        cutoff_reason=cutoff_reason,
        initiative_level="probable",
    )


# ---------------------------------------------------------------------------
# <= 2 KiB Single-Project Historical Context Catalog Builder (§04.2-04.3, M40-M41)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ContextCatalogResult:
    payload: dict[str, Any] | None
    serialized: str
    utf8_bytes: int
    budget_bytes: int
    initiative_id: str | None
    local_map: dict[str, ContextTargetBinding]
    included_ids: tuple[str, ...] = ()
    skipped_ids: tuple[str, ...] = ()
    skipped_reasons: dict[str, str] = field(default_factory=dict)
    rejected_reason: str | None = None


def _item_to_catalog_candidate(
    item: MemoryFact | LookupTarget,
) -> dict[str, Any]:
    if isinstance(item, MemoryFact):
        return {
            "source_id": item.id,
            "project_id": item.project_id,
            "initiative_id": item.initiative_id,
            "issue_id": item.issue_id,
            "target_version_id": item.id,
            "target_pipeline": item.writer_pipeline,
            "subject": item.subject or item.issue_id,
            "aspect_key": item.aspect_key,
            "scope": normalize_scope(item.scope),
            "value": item.value,
            "numeric_value": item.numeric_value,
            "unit": item.unit,
            "qualifiers": [q.to_dict() for q in item.qualifiers],
            "qualifiers_text": tuple(q.text for q in item.qualifiers),
            "modality": item.modality,
            "last_active_at": item.occurred_at or item.effective_from or item.known_at or "",
            "known_at": item.known_at,
            "recipient_ids": (item.recipient_id,) if item.recipient_id else (),
            "excluded": item.status in {"forgotten", "unavailable", "disabled"},
            "time_trusted": item.time_trusted or item.has_explicit_effective_window,
        }
    return {
        "source_id": item.target_version_id or item.target_id,
        "project_id": item.project_id,
        "initiative_id": item.initiative_id,
        "issue_id": item.issue_id or item.target_id,
        "target_version_id": item.target_version_id or item.target_id,
        "target_pipeline": item.writer_pipeline,
        "subject": item.subject or item.initiative_name,
        "aspect_key": item.aspect_key,
        "scope": normalize_scope(item.scope),
        "value": item.value,
        "numeric_value": item.numeric_value,
        "unit": item.unit,
        "qualifiers": [q.to_dict() for q in item.qualifiers],
        "qualifiers_text": tuple(q.text for q in item.qualifiers),
        "modality": item.modality,
        "last_active_at": item.last_active_at or "",
        "known_at": item.known_at,
        "recipient_ids": item.recipient_ids,
        "excluded": item.excluded,
        "time_trusted": True,
    }


def build_context(
    selection: CandidateSelectionResult,
    facts_or_targets: Sequence[MemoryFact | LookupTarget],
    *,
    project_id: str,
    purpose: str = "post_meeting_learning",
    recipient_id: str | None = None,
    grant_epoch: int = 1,
    meeting_learning_allowed: bool = True,
    history_assist_allowed: bool = True,
    allowed_purposes: AbstractSet[str] | None = None,
    max_bytes: int = DEFAULT_CONTEXT_MAX_BYTES,
    remaining_context_bytes: int | None = 16384,
    reserved_margin_bytes: int = 4096,
    would_force_chapter_split: bool = False,
    include_values: bool = True,
    query_known_at: str | None = None,
    recent_reference_iso: str | None = None,
) -> ContextCatalogResult:
    """Build single-initiative <= 2 KiB temporary model alignment catalog (§4.2-§4.3, §9.2, M40-M41).

    Guarantees:
    - Returns empty catalog when permissions are missing, remaining context is unknown/tight,
      chapter splitting would be forced, or initiative is mixed/probable/meeting_only.
    - Never exposes internal stable IDs (`issue_id`, `e2-v1`) in `serialized` payload; maps `c1..cN` locally.
    - Never truncates `qualifiers`, exceptions, negations, or units to squeeze into `max_bytes`;
      oversized items are skipped whole.
    """
    eff_budget = max(0, min(max_bytes, DEFAULT_CONTEXT_MAX_BYTES if max_bytes > DEFAULT_CONTEXT_MAX_BYTES else max_bytes))

    def _empty(reason: str) -> ContextCatalogResult:
        return ContextCatalogResult(
            payload=None,
            serialized="",
            utf8_bytes=0,
            budget_bytes=eff_budget,
            initiative_id=None,
            local_map={},
            rejected_reason=reason,
        )

    if not meeting_learning_allowed:
        return _empty("meeting_learning_disallowed")
    if not history_assist_allowed:
        return _empty("history_assist_disallowed")
    if allowed_purposes is not None and purpose not in allowed_purposes:
        return _empty("purpose_not_authorized")
    if not recipient_id:
        return _empty("missing_recipient_id")
    if would_force_chapter_split:
        return _empty("would_force_chapter_split")
    if remaining_context_bytes is None:
        return _empty("unknown_remaining_context")
    available_after_margin = remaining_context_bytes - reserved_margin_bytes
    if available_after_margin <= 0:
        return _empty("insufficient_remaining_context")

    eff_budget = min(max_bytes, available_after_margin)
    if eff_budget <= 0:
        return _empty("zero_byte_budget")

    # §4.2 step 3 & §5.1: Only attach catalog when single initiative attribution is `exact`!
    eff_init_level = selection.initiative_level if selection.initiative_level != "meeting_only" else selection.level
    if selection.mixed_initiatives or eff_init_level != "exact" or not selection.initiative_id:
        reason = "mixed_initiatives" if selection.mixed_initiatives else f"initiative_not_exact:{eff_init_level}"
        return _empty(reason)

    target_initiative = selection.initiative_id
    known_cutoff = parse_time_point(query_known_at, end_of_day_if_date=True)
    ref_time = parse_time_point(recent_reference_iso or query_known_at, end_of_day_if_date=True)
    matched_scores: dict[str, int] = {}
    for hit in selection.matched:
        if hit.target.initiative_id == target_initiative:
            key = hit.target.target_version_id or hit.target.target_id
            matched_scores[key] = max(matched_scores.get(key, 0), hit.score + (100 if hit.level == "exact" else 0))

    raw_candidates = [_item_to_catalog_candidate(item) for item in facts_or_targets]
    skipped_ids: list[str] = []
    skipped_reasons: dict[str, str] = {}
    filtered: list[dict[str, Any]] = []
    seen_versions: set[str] = set()

    for cand in raw_candidates:
        cid = str(cand["source_id"])
        if cid in seen_versions:
            continue
        seen_versions.add(cid)
        if cand["project_id"] != project_id:
            continue
        if cand["initiative_id"] != target_initiative:
            skipped_ids.append(cid)
            skipped_reasons[cid] = "other_initiative"
            continue
        if cand["excluded"]:
            skipped_ids.append(cid)
            skipped_reasons[cid] = "excluded_or_retired"
            continue
        if not cand["time_trusted"]:
            skipped_ids.append(cid)
            skipped_reasons[cid] = "untrusted_time_historical_only"
            continue
        if cand["recipient_ids"] and recipient_id not in cand["recipient_ids"]:
            skipped_ids.append(cid)
            skipped_reasons[cid] = "recipient_mismatch"
            continue
        if known_cutoff is not None and cand["known_at"]:
            ck = parse_time_point(cand["known_at"])
            if ck is not None and ck.instant > known_cutoff.instant:
                skipped_ids.append(cid)
                skipped_reasons[cid] = "future_known_at"
                continue
        if not cand["aspect_key"]:
            skipped_ids.append(cid)
            skipped_reasons[cid] = "missing_aspect_key"
            continue
        filtered.append(cand)

    if not filtered:
        return ContextCatalogResult(
            payload=None,
            serialized="",
            utf8_bytes=0,
            budget_bytes=eff_budget,
            initiative_id=target_initiative,
            local_map={},
            skipped_ids=tuple(skipped_ids),
            skipped_reasons=skipped_reasons,
            rejected_reason="no_eligible_candidates",
        )

    # Sort: direct match score -> confirmed/qualified over proposed -> recent 30d boost (never filtering out >180d!)
    modality_priority = {"confirmed": 3, "qualified": 2, "progress": 1, "proposed": 0}

    def _cand_priority(c: dict[str, Any]) -> tuple[int, int, int, str, str]:
        cid = str(c["source_id"])
        hit_score = matched_scores.get(cid, 0)
        recent_30d = 0
        if ref_time is not None and c["last_active_at"]:
            la = parse_time_point(c["last_active_at"])
            if la is not None and timedelta(0) <= (ref_time.instant - la.instant) <= timedelta(days=30):
                recent_30d = 1
        return (
            hit_score,
            modality_priority.get(str(c["modality"]), 0),
            recent_30d,
            str(c["last_active_at"]),
            cid,
        )

    filtered.sort(key=_cand_priority, reverse=True)
    capped = filtered[:MAX_CONTEXT_CANDIDATES]
    for extra in filtered[MAX_CONTEXT_CANDIDATES:]:
        eid = str(extra["source_id"])
        skipped_ids.append(eid)
        skipped_reasons[eid] = "candidate_count_cap"

    wire_items: list[dict[str, Any]] = []
    local_map: dict[str, ContextTargetBinding] = {}
    included_ids: list[str] = []

    for cand in capped:
        cid = str(cand["source_id"])
        next_ref = f"c{len(wire_items) + 1}"
        wire_entry: dict[str, Any] = {
            "ref": next_ref,
            "subject": cand["subject"],
            "aspect_key": cand["aspect_key"],
        }
        if cand["scope"]:
            wire_entry["scope"] = cand["scope"]

        # §4.3: When value is included (or qualifiers distinguish the rule), keep ALL qualifiers, unit, exceptions intact!
        has_quals = bool(cand["qualifiers"])
        if include_values or has_quals:
            if cand["value"]:
                wire_entry["value"] = cand["value"]
            if cand["unit"]:
                wire_entry["unit"] = cand["unit"]
            if has_quals:
                wire_entry["qualifiers"] = [
                    {
                        "role": q["role"],
                        "text": q["text"],
                        **({"applies_scope": q["applies_scope"]} if q.get("applies_scope") else {}),
                        **({"effective_from": q["effective_from"]} if q.get("effective_from") else {}),
                        **({"effective_to": q["effective_to"]} if q.get("effective_to") else {}),
                    }
                    for q in cand["qualifiers"]
                ]

        trial_payload = {"catalog": [*wire_items, wire_entry]}
        trial_serialized = json.dumps(trial_payload, ensure_ascii=False, separators=(",", ":"))
        trial_bytes = len(trial_serialized.encode("utf-8"))
        if trial_bytes > eff_budget:
            # Never truncate qualifiers to make it fit! Skip whole item and check remaining smaller items.
            skipped_ids.append(cid)
            skipped_reasons[cid] = "byte_budget_exceeded"
            continue

        wire_items.append(wire_entry)
        included_ids.append(cid)
        local_map[next_ref] = ContextTargetBinding(
            local_ref=next_ref,
            project_id=project_id,
            initiative_id=target_initiative,
            issue_id=str(cand["issue_id"]),
            target_version_id=str(cand["target_version_id"]),
            target_pipeline=int(cand["target_pipeline"]),
            subject=str(cand["subject"]),
            aspect_key=str(cand["aspect_key"]),
            scope=str(cand["scope"]),
            value=str(cand["value"]),
            numeric_value=cand["numeric_value"],
            unit=str(cand["unit"]),
            qualifiers_text=tuple(cand["qualifiers_text"]),
            grant_epoch=grant_epoch,
            recipient_id=recipient_id,
            target_current=True,
        )

    if not wire_items:
        return ContextCatalogResult(
            payload=None,
            serialized="",
            utf8_bytes=0,
            budget_bytes=eff_budget,
            initiative_id=target_initiative,
            local_map={},
            included_ids=(),
            skipped_ids=tuple(skipped_ids),
            skipped_reasons=skipped_reasons,
            rejected_reason="all_candidates_exceeded_byte_budget",
        )

    final_payload = {"catalog": wire_items}
    final_serialized = json.dumps(final_payload, ensure_ascii=False, separators=(",", ":"))
    return ContextCatalogResult(
        payload=final_payload,
        serialized=final_serialized,
        utf8_bytes=len(final_serialized.encode("utf-8")),
        budget_bytes=eff_budget,
        initiative_id=target_initiative,
        local_map=local_map,
        included_ids=tuple(included_ids),
        skipped_ids=tuple(skipped_ids),
        skipped_reasons=skipped_reasons,
        rejected_reason=None,
    )


# ---------------------------------------------------------------------------
# Source Lineage (`source_root`) Deduplication (§4.4, M09, M48)
# ---------------------------------------------------------------------------

def resolve_source_root(
    *,
    source_root: str = "",
    recording_session_id: str = "",
    origin_meeting_id: str = "",
    exported_from_meeting_id: str = "",
    import_source_id: str = "",
    audio_digest: str = "",
    meeting_id: str = "",
    duplicate_of: str = "",
    lineage_verified: bool = True,
) -> str:
    """Compute canonical `source_root` so dual-track, transcode, re-import & Vera export backflow count as 1 vote (§4.4, M09)."""
    for explicit in (
        source_root,
        duplicate_of,
        exported_from_meeting_id,
        origin_meeting_id,
        recording_session_id,
        import_source_id,
        audio_digest,
    ):
        cleaned = _clean_text(explicit)
        if cleaned:
            return cleaned
    if not lineage_verified:
        return "unverified_shared_lineage"
    return _clean_text(meeting_id) or "unknown_source"


def count_independent_sources(facts: Sequence[MemoryFact]) -> int:
    """Count distinct verified `source_root` lineages across supporting facts (§4.4, M09, M48)."""
    roots: set[str] = set()
    has_unverified = False
    for f in facts:
        sr = _clean_text(f.source_root)
        if not sr or sr == "unverified_shared_lineage":
            has_unverified = True
        else:
            roots.add(sr)
    if not roots and has_unverified:
        return 1
    return len(roots)


# ---------------------------------------------------------------------------
# Deterministic Issue Resolution Engine (§03, §06, F2, F5, M01-M05, M21, M25-M29, M44-M45, M55)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProgressRecord:
    fact_id: str
    deliverable: str
    batch: str
    stage: str
    text: str
    assignee: str
    promisor: str
    due_at: str | None
    occurred_at: str | None
    source_root: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class IssueResolution:
    issue_id: str
    aspect_key: str
    scope: str
    status: ResolutionStatus
    current_value: str | None
    current_numeric_value: float | int | None
    current_unit: str
    active_fact: MemoryFact | None
    effective_from: str | None
    effective_to: str | None
    qualifiers: tuple[Qualifier, ...] = ()
    unmet_prerequisites: tuple[str, ...] = ()
    active_risks: tuple[str, ...] = ()
    reconsideration_reasons: tuple[str, ...] = ()
    suspended_fact: MemoryFact | None = None
    resume_conditions: tuple[str, ...] = ()
    pause_intervals: tuple[tuple[str | None, str | None], ...] = ()
    scheduled_future: tuple[MemoryFact, ...] = ()
    proposals: tuple[MemoryFact, ...] = ()
    progress_items: tuple[ProgressRecord, ...] = ()
    historical_facts: tuple[MemoryFact, ...] = ()
    untrusted_historical_facts: tuple[MemoryFact, ...] = ()
    conflicting_facts: tuple[MemoryFact, ...] = ()
    independent_source_count: int = 0
    allow_proactive_use: bool = False
    allow_condition_alert: bool = False
    is_backfilled: bool = False
    conditions_complete: bool = True
    applied_exception: bool = False
    rejected_relations: tuple[dict[str, Any], ...] = ()
    dependency_version_ids: tuple[str, ...] = ()
    unrestorable_in_replay: tuple[str, ...] = ()
    summary_cn: str = ""


def _fact_effective_start(fact: MemoryFact) -> ParsedTime | None:
    return parse_time_point(fact.effective_from or (fact.occurred_at if fact.time_trusted else None))


def _fact_effective_end(fact: MemoryFact) -> ParsedTime | None:
    return parse_time_point(fact.effective_to, end_of_day_if_date=False)


def _fact_in_effective_window(fact: MemoryFact, query_pt: ParsedTime | None) -> tuple[bool, bool]:
    """Return `(is_currently_effective, is_future_scheduled)` under `[effective_from, effective_to)` (§3.4)."""
    start = _fact_effective_start(fact)
    end = _fact_effective_end(fact)
    if query_pt is None:
        if end is not None and start is not None and end.instant <= start.instant:
            return False, False
        return True, False

    q_inst = query_pt.instant
    if query_pt.is_date_only:
        # Querying by calendar date YYYY-MM-DD checks applicability on that day
        q_day_end = datetime(
            query_pt.date_part.year, query_pt.date_part.month, query_pt.date_part.day,
            23, 59, 59, 999999, tzinfo=_DEFAULT_TZ,
        )
        q_day_start = datetime(
            query_pt.date_part.year, query_pt.date_part.month, query_pt.date_part.day,
            0, 0, 0, tzinfo=_DEFAULT_TZ,
        )
        if start is not None:
            if start.is_date_only:
                if start.date_part > query_pt.date_part:
                    return False, True
            elif start.instant > q_day_end:
                return False, True
        if end is not None:
            # Right-open [effective_from, effective_to): expired when effective_to <= query_date!
            if end.is_date_only:
                if query_pt.date_part >= end.date_part:
                    return False, False
            elif q_day_start >= end.instant:
                return False, False
        return True, False

    if start is not None and start.instant > q_inst:
        return False, True
    if end is not None and q_inst >= end.instant:
        return False, False
    return True, False


def _fact_is_retracted(fact: MemoryFact, retracted_sources: AbstractSet[str]) -> bool:
    if fact.status in {"forgotten", "unavailable"}:
        return True
    if fact.id in retracted_sources or (fact.source_root and fact.source_root in retracted_sources):
        return True
    for ev in fact.evidence:
        if (
            ev.meeting_id in retracted_sources
            or ev.segment_id in retracted_sources
            or f"{ev.meeting_id}:{ev.segment_id}" in retracted_sources
        ):
            return True
    return False


def _trigger_matches(clause: Qualifier, event_qual: Qualifier, event_text: str) -> bool:
    if clause.trigger_key and event_qual.trigger_key and clause.trigger_key == event_qual.trigger_key:
        return True
    c_folded = folded(clause.text)
    e_folded = folded(f"{event_qual.text} {event_text}")
    # Check shared domain condition keywords (e.g. "压测" + ("不过" / "没过" / "未过" / "失败"))
    if "压测" in c_folded and "压测" in e_folded:
        if any(w in e_folded for w in ("没过", "未过", "不过", "未通过", "失败", "不达标")):
            return True
    c_alnum = _alnum_key(clause.text)
    e_alnum = _alnum_key(f"{event_qual.text} {event_text}")
    for kw in ("预算批复", "预算获批", "法务审批", "安全评审", "合同签署", "压测通过", "复测通过", "试点验收"):
        if kw[:2] in c_alnum and kw in e_alnum:
            return True
    if len(c_alnum) >= 4 and c_alnum[:4] in e_alnum:
        return True
    return False


def _prerequisite_satisfied(prereq: Qualifier, satisfying_facts: Sequence[MemoryFact]) -> bool:
    p_folded = folded(prereq.text)
    for f in satisfying_facts:
        for q in f.qualifiers:
            if q.role == "condition_met":
                if prereq.trigger_key and q.trigger_key and prereq.trigger_key == q.trigger_key:
                    return True
                q_folded = folded(f"{q.text} {f.value}")
                if "压测" in p_folded and "压测" in q_folded and any(w in q_folded for w in ("通过", "已过", "达标")):
                    return True
                if "预算" in p_folded and "预算" in q_folded and any(w in q_folded for w in ("批复", "获批", "通过", "到位")):
                    return True
                p_core = re.sub(r"^(?:须|需|待|等)|(?:方可|才能|才可|后).*$", "", _alnum_key(prereq.text))
                if len(p_core) >= 2 and p_core in _alnum_key(f"{q.text} {f.value}"):
                    return True
    return False


def _is_scoped_exemption(fact: MemoryFact) -> bool:
    return bool(
        fact.is_exception
        or any(q.role == "exemption_scope" or bool(q.applies_scope) for q in fact.qualifiers)
    )


def _scope_applies_to_query(fact: MemoryFact, query_scope: str, query_client: str) -> bool:
    f_scope = normalize_scope(fact.scope)
    q_scope = normalize_scope(query_scope)
    q_client = normalize_scope(query_client)

    # Check qualifier-level exception scope (M27: general rule + temporary pilot_customer / pilot_group_a exception)
    exc_scopes = [normalize_scope(q.applies_scope) for q in fact.qualifiers if q.applies_scope]
    if _is_scoped_exemption(fact):
        target_subscopes = [s for s in (f_scope, *exc_scopes) if s and s != "general"]
        if target_subscopes:
            return bool((q_client and q_client in target_subscopes) or (q_scope and q_scope in target_subscopes))

    if not q_scope:
        return not f_scope or f_scope == "general" or not q_client
    if f_scope == q_scope:
        return True
    if f_scope == "general":
        return True
    return False


def _manual_target_protected(manual_fact: MemoryFact, auto_fact: MemoryFact) -> bool:
    """Protect `manual` / `corrected` records against ungrounded or older/undated automatic `learned` override (F2, §7.4, M38)."""
    if manual_fact.origin not in {"manual", "corrected"} or auto_fact.origin != "learned":
        return False
    if not auto_fact.time_trusted and not auto_fact.has_explicit_effective_window:
        return True
    manual_mids = {ev.meeting_id for ev in manual_fact.evidence if ev.meeting_id}
    auto_mids = {ev.meeting_id for ev in auto_fact.evidence if ev.meeting_id}
    if manual_mids and auto_mids and (manual_mids & auto_mids):
        return True

    manual_ts: float | None = manual_fact.asserted_at if manual_fact.asserted_at > 0 else None
    if manual_ts is None:
        m_pt = parse_time_point(
            manual_fact.effective_from or manual_fact.occurred_at or manual_fact.known_at,
            end_of_day_if_date=True,
        )
        if m_pt is not None:
            manual_ts = m_pt.instant.timestamp()

    a_pt = _fact_effective_start(auto_fact)
    auto_ts: float | None = a_pt.instant.timestamp() if a_pt is not None else None

    # Fail-closed: unless auto fact has a trusted timestamp strictly newer than the manual anchor, protect manual!
    if manual_ts is None or auto_ts is None:
        return True
    return auto_ts <= manual_ts


def _canonical_fact_order_key(fact: MemoryFact) -> tuple[str, int, str]:
    """Order-independent canonical tie-break key so `resolve_issue([A, B]) == resolve_issue([B, A])` (M28)."""
    pt = parse_time_point(fact.occurred_at or fact.effective_from or fact.known_at)
    iso_key = pt.instant.astimezone(timezone.utc).isoformat() if pt is not None else ""
    min_seq = min((ev.event_seq for ev in fact.evidence), default=0)
    return (iso_key, min_seq, fact.id)


def resolve_issue(
    facts: Sequence[MemoryFact],
    *,
    issue_id: str,
    aspect_key: str,
    scope: str = "",
    query_client: str = "",
    effective_at: str | None = None,
    known_at: str | None = None,
    project_id: str | None = None,
    actor: str | None = None,
    purpose: str = "ask",
    recipient_id: str | None = None,
    grant_epoch: int | None = None,
    tombstones: Sequence[InvalidationTombstone] = (),
    retracted_sources: AbstractSet[str] = frozenset(),
) -> IssueResolution:
    """Deterministically settle an `(issue_id, aspect_key, scope)` timeline (§06, F2, F5).

    Enforces:
    - M55 / F5: `time_trusted=False` (without grounded explicit effective window) goes strictly to
      `untrusted_historical_facts`, never replacing active values and never triggering `disputed` freeze.
    - M21: Deleting or hiding an explicit successor NEVER resurrects its retired precursor, and progress
      events (e.g. '已到货') never act as new `confirmed` approvals.
    - M28: Cycle rejection and complete invariance to input list permutation.
    - M25-M27: `suspend` / conditional `resume`, `revoke` gap non-fallback, and `[from, to)` scoped exemptions.
    - M38 / F2: `manual` / `corrected` records protected against ungrounded automatic `v11` overwrite.
    """
    del actor, grant_epoch  # Reserved access context hooks for storage caller auditing
    norm_query_scope = normalize_scope(scope)
    norm_query_client = normalize_scope(query_client)
    known_pt = parse_time_point(known_at, end_of_day_if_date=True)
    eff_pt = parse_time_point(effective_at, end_of_day_if_date=False)

    all_aspect_keys = [f.aspect_key for f in facts if f.issue_id == issue_id and f.aspect_key]
    canon_query_aspect = normalize_aspect_key(aspect_key, existing_keys=all_aspect_keys)

    # Check matching tombstones first (§6.2 step 2)
    matching_tombstones = [
        tb for tb in tombstones
        if tb.issue_id == issue_id
        and (not tb.aspect_key or normalize_aspect_key(tb.aspect_key, existing_keys=[canon_query_aspect]) == canon_query_aspect)
        and (not tb.scope or not norm_query_scope or normalize_scope(tb.scope) == norm_query_scope)
    ]
    if any(tb.reason == "forgotten" and not tb.retired_version_ids for tb in matching_tombstones):
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="proposed_or_unsupported",
            current_value=None,
            current_numeric_value=None,
            current_unit="",
            active_fact=None,
            effective_from=None,
            effective_to=None,
            summary_cn="该事项记忆已清除，当前无可用记录。",
        )

    retired_by_tombstone: set[str] = {
        vid for tb in matching_tombstones for vid in tb.retired_version_ids
    }
    has_deleted_successor_tombstone = any(tb.successor_removed for tb in matching_tombstones)

    # Collect matching facts in canonical order (input-order invariant!)
    domain_facts = sorted(
        (
            f for f in facts
            if (project_id is None or f.project_id == project_id)
            and f.issue_id == issue_id
            and normalize_aspect_key(f.aspect_key, existing_keys=[canon_query_aspect, *all_aspect_keys]) == canon_query_aspect
        ),
        key=_canonical_fact_order_key,
    )

    # Track precursors retired by ANY explicit change AND restrictive supplements retracted (M04, M21)!
    retired_by_hidden_or_deleted_successor: set[str] = set()
    targets_with_retracted_restrictive_supplement: dict[str, set[str]] = {}
    all_by_id_raw = {f.id: f for f in domain_facts}
    for f in domain_facts:
        is_unavail = (
            _fact_is_retracted(f, retracted_sources)
            or f.id in retired_by_tombstone
            or (recipient_id is not None and f.recipient_id is not None and f.recipient_id != recipient_id)
        )
        if is_unavail and (f.time_trusted or f.has_explicit_effective_window):
            if f.modality == "confirmed":
                for chg in f.changes:
                    if chg.relation in {"replace", "revoke"} and chg.target:
                        retired_by_hidden_or_deleted_successor.add(chg.target)
            if f.modality in {"confirmed", "qualified"}:
                restrictive_texts = {
                    _alnum_key(q.text)
                    for q in f.qualifiers
                    if q.role in {"condition", "prerequisite", "exception", "requirement"} and _alnum_key(q.text)
                }
                if restrictive_texts:
                    for chg in f.changes:
                        if chg.relation == "supplement" and chg.target:
                            targets_with_retracted_restrictive_supplement.setdefault(chg.target, set()).update(restrictive_texts)

    visible_facts: list[MemoryFact] = []
    unrestorable_in_replay: list[str] = []
    for f in domain_facts:
        if _fact_is_retracted(f, retracted_sources):
            continue
        if f.id in retired_by_tombstone and any(
            tb.reason == "forgotten" and f.id in tb.retired_version_ids for tb in matching_tombstones
        ):
            continue
        if recipient_id is not None and f.recipient_id is not None and f.recipient_id != recipient_id:
            continue
        if purpose == "replay" and f.known_at is None:
            unrestorable_in_replay.append(f.id)
            continue
        if known_pt is not None and f.known_at is not None:
            fk = parse_time_point(f.known_at)
            if fk is not None and fk.instant > known_pt.instant:
                continue
        if not _scope_applies_to_query(f, norm_query_scope, norm_query_client):
            continue
        visible_facts.append(f)

    # Step 4 (F5 / M55): Partition `time_trusted=False` without independent absolute effective window!
    untrusted_historical: list[MemoryFact] = []
    trusted_facts: list[MemoryFact] = []
    for f in visible_facts:
        if not f.time_trusted and not f.has_explicit_effective_window:
            untrusted_historical.append(f)
        else:
            trusted_facts.append(f)

    proposals = [f for f in trusted_facts if f.modality == "proposed"]
    progress_facts = [f for f in trusted_facts if f.modality == "progress"]
    # Value-bearing scoped exemptions (`is_exception` / `exemption_scope`) participate in active rule settlement (M27)
    qualified_facts = [
        f for f in trusted_facts
        if f.modality == "qualified" and not (_is_scoped_exemption(f) and bool(_clean_text(f.value)))
    ]
    confirmed_facts = [
        f for f in trusted_facts
        if f.modality == "confirmed" or (f.modality == "qualified" and _is_scoped_exemption(f) and bool(_clean_text(f.value)))
    ]

    # Build chronological progress records (§6.4, M01, M29: preserve every distinct stage!)
    progress_records: list[ProgressRecord] = []
    for pf in progress_facts:
        wi = pf.work_item
        progress_records.append(ProgressRecord(
            fact_id=pf.id,
            deliverable=wi.deliverable if wi and wi.deliverable else (pf.subject or pf.issue_id),
            batch=wi.batch if wi else "",
            stage=wi.stage if wi and wi.stage else "progress",
            text=pf.value,
            assignee=wi.assignee if wi else "",
            promisor=wi.promisor if wi else "",
            due_at=wi.due_at if wi else None,
            occurred_at=pf.occurred_at,
            source_root=pf.source_root,
            evidence_ids=pf.evidence_ids,
        ))

    if not confirmed_facts:
        if untrusted_historical:
            return IssueResolution(
                issue_id=issue_id,
                aspect_key=canon_query_aspect,
                scope=norm_query_scope,
                status="historical_only",
                current_value=None,
                current_numeric_value=None,
                current_unit="",
                active_fact=None,
                effective_from=None,
                effective_to=None,
                proposals=tuple(proposals),
                progress_items=tuple(progress_records),
                untrusted_historical_facts=tuple(untrusted_historical),
                independent_source_count=count_independent_sources(untrusted_historical),
                allow_proactive_use=False,
                unrestorable_in_replay=tuple(unrestorable_in_replay),
                summary_cn="仅核实到原日期未确认的历史记录，当前决定无法确认。",
            )
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="proposed_or_unsupported",
            current_value=None,
            current_numeric_value=None,
            current_unit="",
            active_fact=None,
            effective_from=None,
            effective_to=None,
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            independent_source_count=count_independent_sources(proposals),
            allow_proactive_use=False,
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn=(
                f"讨论过{proposals[-1].value}，尚未找到批准记录。"
                if proposals
                else "当前尚无已确认的决定依据。"
            ),
        )

    confirmed_by_id: dict[str, MemoryFact] = {f.id: f for f in confirmed_facts}

    # Resolve out-of-order `pending_precursor` links when older meeting arrives later (§6.2, M02)
    synthetic_edges: list[tuple[str, Relation, str]] = []  # (actor_fact_id, relation, target_fact_id)
    rejected_relations: list[dict[str, Any]] = []

    for f in confirmed_facts:
        has_explicit_target = any(c.target in confirmed_by_id for c in f.changes if c.target)
        if not has_explicit_target and f.pending_precursor is not None:
            hint = f.pending_precursor
            f_time = _fact_effective_start(f)
            candidates_for_hint: list[MemoryFact] = []
            for cand in confirmed_facts:
                if cand.id == f.id or cand.is_exception:
                    continue
                if any(c.relation in {"suspend", "revoke", "resume"} for c in cand.changes):
                    continue
                c_time = _fact_effective_start(cand)
                if f_time is not None and c_time is not None and c_time.instant >= f_time.instant:
                    continue
                val_match = (
                    (hint.numeric_value is not None and cand.numeric_value == hint.numeric_value)
                    or (hint.value and _alnum_key(hint.value) == _alnum_key(cand.value))
                )
                unit_ok = not hint.unit or not cand.unit or units_comparable(hint.unit, cand.unit)
                if val_match and unit_ok:
                    candidates_for_hint.append(cand)
            if len(candidates_for_hint) == 1:
                synthetic_edges.append((f.id, "replace", candidates_for_hint[0].id))

        # Same-meeting explicit later correction (`event_seq` strictly later within same meeting & same scope)
        if not has_explicit_target and any(c.relation == "replace" and c.target is None for c in f.changes):
            f_mids = {ev.meeting_id for ev in f.evidence if ev.meeting_id}
            f_min_seq = min((ev.event_seq for ev in f.evidence), default=0)
            earlier_same_meeting = [
                cand for cand in confirmed_facts
                if cand.id != f.id
                and {ev.meeting_id for ev in cand.evidence if ev.meeting_id} == f_mids
                and len(f_mids) == 1
                and max((ev.event_seq for ev in cand.evidence), default=0) < f_min_seq
                and normalize_scope(cand.scope) == normalize_scope(f.scope)
                and _alnum_key(cand.value) != _alnum_key(f.value)
                and not any(c.relation in {"suspend", "revoke", "resume"} for c in cand.changes)
            ]
            if earlier_same_meeting:
                latest_earlier = max(earlier_same_meeting, key=lambda x: max((ev.event_seq for ev in x.evidence), default=0))
                synthetic_edges.append((f.id, "replace", latest_earlier.id))

    # Out-of-order backfilled / late-date-confirmed strictly earlier historical records (§6.2, M02, M55):
    # When `old_f` occurred on a strictly earlier day/timestamp than `later_f` (`old_end < later_start`),
    # AND either `old_f` entered memory after `later_f` (`old_known > later_known`, so `later_f` could not
    # hold an explicit pointer to `old_f.id`), `old_f` had its historical date confirmed retroactively,
    # or `later_f` is part of an explicit `replace` chain while `old_f` has no outgoing replacement edge,
    # `old_f` settles as a historical precursor superseded by the earliest qualifying `later_f`.
    pure_ctrl_candidates = {
        f.id for f in confirmed_facts
        if f.changes and all(c.relation in {"suspend", "revoke", "resume"} for c in f.changes)
    }
    for old_f in confirmed_facts:
        if _is_scoped_exemption(old_f) or old_f.id in pure_ctrl_candidates:
            continue
        old_has_replace = any(c.relation == "replace" and c.target in confirmed_by_id for c in old_f.changes)
        old_end = parse_time_point(old_f.occurred_at or old_f.effective_from, end_of_day_if_date=True)
        if old_end is None:
            continue
        old_known = parse_time_point(old_f.known_at)
        later_superseding: list[tuple[ParsedTime, MemoryFact]] = []
        for later_f in confirmed_facts:
            if later_f.id == old_f.id or _is_scoped_exemption(later_f) or later_f.id in pure_ctrl_candidates:
                continue
            if any(c.target == later_f.id and c.relation in {"replace", "revoke", "suspend"} for c in old_f.changes):
                continue
            if _manual_target_protected(old_f, later_f):
                continue
            later_start = parse_time_point(later_f.occurred_at or later_f.effective_from, end_of_day_if_date=False)
            if later_start is None or not (old_end.instant < later_start.instant):
                continue
            later_known = parse_time_point(later_f.known_at)
            out_of_order_known = (
                old_known is not None and later_known is not None and old_known.instant > later_known.instant
            )
            retro_date_confirmed = (
                old_f.time_source in {"user_confirmed", "owner_confirmed"} and not old_has_replace
            )
            established_chain_after = (
                any(c.relation == "replace" and c.target in confirmed_by_id for c in later_f.changes)
                and not old_has_replace
            )
            if out_of_order_known or retro_date_confirmed or established_chain_after:
                later_superseding.append((later_start, later_f))
        if later_superseding:
            later_superseding.sort(key=lambda pair: (pair[0].instant.astimezone(timezone.utc).isoformat(), pair[1].id))
            earliest_later = later_superseding[0][1]
            synthetic_edges.append((earliest_later.id, "replace", old_f.id))

    # Build directed mutation edges with cycle detection & manual/corrected protection (M28, M38)
    raw_edges: list[tuple[str, Relation, str]] = []
    for f in confirmed_facts:
        for chg in f.changes:
            if chg.relation in {"replace", "suspend", "revoke", "resume", "supplement"} and chg.target:
                raw_edges.append((f.id, chg.relation, chg.target))
    for edge in synthetic_edges:
        if edge not in raw_edges:
            raw_edges.append(edge)

    # Step A: Filter existence and owner manual/corrected protection BEFORE full-graph cycle analysis
    pre_edges: list[tuple[str, Relation, str]] = []
    full_adj: dict[str, set[str]] = {}
    for actor_id, rel, target_id in raw_edges:
        actor_fact = confirmed_by_id.get(actor_id)
        if actor_fact is None:
            continue
        target_fact = confirmed_by_id.get(target_id)
        if target_fact is None and rel in {"revoke", "suspend"}:
            # 1) Walk raw domain control chain if an intermediate control step (e.g. retracted `resume`) is non-visible
            cur_raw = all_by_id_raw.get(target_id)
            seen_raw = {target_id}
            while cur_raw is not None and target_fact is None:
                nxt_tid = next(
                    (c.target for c in cur_raw.changes if c.relation in {"suspend", "resume", "revoke"} and c.target),
                    None,
                )
                if not nxt_tid or nxt_tid in seen_raw:
                    break
                seen_raw.add(nxt_tid)
                if nxt_tid in confirmed_by_id:
                    target_id = nxt_tid
                    target_fact = confirmed_by_id[nxt_tid]
                    break
                cur_raw = all_by_id_raw.get(nxt_tid)
            # 2) If intermediate control meeting was never ingested, bind `revoke`/`suspend` to the sole earlier root in same scope
            if target_fact is None:
                actor_pt = _fact_effective_start(actor_fact)
                earlier_roots = [
                    cand for cand in confirmed_facts
                    if cand.id != actor_id
                    and cand.id not in pure_ctrl_candidates
                    and not _is_scoped_exemption(cand)
                    and normalize_scope(cand.scope) == normalize_scope(actor_fact.scope)
                    and (
                        actor_pt is None
                        or (
                            (c_pt := _fact_effective_start(cand)) is not None
                            and c_pt.instant < actor_pt.instant
                        )
                    )
                ]
                if len(earlier_roots) == 1:
                    target_id = earlier_roots[0].id
                    target_fact = earlier_roots[0]
        if target_fact is None:
            continue
        if rel in {"replace", "suspend", "revoke"} and _manual_target_protected(target_fact, actor_fact):
            rejected_relations.append({
                "actor_id": actor_id,
                "relation": rel,
                "target_id": target_id,
                "reason": "manual_override_protected",
            })
            continue
        pre_edges.append((actor_id, rel, target_id))
        full_adj.setdefault(target_id, set()).add(actor_id)

    # Step B: Order-independent SCC / reverse-reachability cycle rejection (M28).
    # Directed edge `target_id -> actor_id` lies on a cycle in `full_adj` iff `actor_id` can reach `target_id`.
    # Rejecting ALL intra-SCC and self-loop edges guarantees a cycle-free condensation DAG without dictionary-order bias!
    def _participates_in_cycle(actor_id: str, target_id: str) -> bool:
        if actor_id == target_id:
            return True
        stack = [actor_id]
        visited: set[str] = {actor_id}
        while stack:
            cur = stack.pop()
            for nxt in full_adj.get(cur, ()):
                if nxt == target_id:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        return False

    accepted_edges: list[tuple[str, Relation, str]] = []
    for actor_id, rel, target_id in pre_edges:
        if _participates_in_cycle(actor_id, target_id):
            rejected_relations.append({
                "actor_id": actor_id,
                "relation": rel,
                "target_id": target_id,
                "reason": "cycle_detected",
            })
            continue
        accepted_edges.append((actor_id, rel, target_id))

    # Separate currently effective vs future-scheduled confirmed facts at `eff_pt`
    effective_now_ids: set[str] = set()
    scheduled_future: list[MemoryFact] = []
    expired_exception_ids: set[str] = set()

    for f in confirmed_facts:
        in_win, is_future = _fact_in_effective_window(f, eff_pt)
        if is_future:
            scheduled_future.append(f)
        elif in_win:
            effective_now_ids.add(f.id)
        elif _is_scoped_exemption(f):
            expired_exception_ids.add(f.id)

    # Identify pure control actions (`suspend`, `revoke`, `resume`, non-exemption `supplement`) vs value-bearing decisions
    control_only_ids: set[str] = set()
    control_parent: dict[str, str] = {}
    supplement_targets: dict[str, set[str]] = {}
    supplement_actors_by_target: dict[str, set[str]] = {}
    for actor_id, rel, target_id in accepted_edges:
        if rel in {"suspend", "revoke", "resume"}:
            control_only_ids.add(actor_id)
            control_parent.setdefault(actor_id, target_id)
        elif rel == "supplement":
            act_f = confirmed_by_id.get(actor_id)
            if act_f is None or not _is_scoped_exemption(act_f):
                control_only_ids.add(actor_id)
                supplement_targets.setdefault(actor_id, set()).add(target_id)
                supplement_actors_by_target.setdefault(target_id, set()).add(actor_id)
    # Also facts whose raw changes intended suspend/revoke/resume against a missing/invalid target are not rival active values
    for f in confirmed_facts:
        if f.changes and all(c.relation in {"suspend", "revoke", "resume"} for c in f.changes):
            control_only_ids.add(f.id)

    def _deref_lifecycle_root(target_id: str) -> str:
        cur = target_id
        seen = {cur}
        while cur in control_parent and control_parent[cur] not in seen:
            cur = control_parent[cur]
            seen.add(cur)
        return cur

    # Active replacement edges at `eff_pt`: a replacement takes effect only once the replacing fact is in its effective window!
    # Also propagate retirement transitively along non-exemption `supplement` chains (M07: `f4 replace -> f2`, `f2 supplement -> f1` retires `f1`!).
    replaced_targets_now: dict[str, list[str]] = {}
    for actor_id, rel, target_id in accepted_edges:
        if rel == "replace" and actor_id in effective_now_ids:
            actor_f = confirmed_by_id[actor_id]
            target_f = confirmed_by_id[target_id]
            # A scoped temporary exception does NOT permanently retire the general rule!
            if _is_scoped_exemption(actor_f) and normalize_scope(target_f.scope) == "general":
                continue
            queue = [target_id]
            seen_retired = {actor_id}
            while queue:
                cur_tid = queue.pop(0)
                if cur_tid in seen_retired:
                    continue
                seen_retired.add(cur_tid)
                if actor_id not in replaced_targets_now.setdefault(cur_tid, []):
                    replaced_targets_now[cur_tid].append(actor_id)
                for sup_parent in supplement_targets.get(cur_tid, ()):
                    if sup_parent not in seen_retired:
                        queue.append(sup_parent)
                for sup_child in supplement_actors_by_target.get(cur_tid, ()):
                    if sup_child not in seen_retired:
                        queue.append(sup_child)

    def _evaluate_lifecycle(decision: MemoryFact) -> tuple[
        Literal["active", "suspended", "revoked"],
        MemoryFact | None,
        MemoryFact | None,
        list[str],
        list[tuple[str | None, str | None]],
        list[str],
    ]:
        events: list[tuple[ParsedTime | None, int, Relation, MemoryFact]] = []
        for idx, (actor_id, rel, target_id) in enumerate(accepted_edges):
            if _deref_lifecycle_root(target_id) == decision.id and rel in {"suspend", "revoke", "resume"} and actor_id in effective_now_ids:
                act_f = confirmed_by_id[actor_id]
                events.append((_fact_effective_start(act_f), idx, rel, act_f))
        events.sort(key=lambda item: (
            item[0].instant.astimezone(timezone.utc).isoformat() if item[0] is not None else "",
            item[1],
            item[3].id,
        ))
        state: Literal["active", "suspended", "revoked"] = "active"
        susp_fact: MemoryFact | None = None
        rev_fact: MemoryFact | None = None
        res_conds: list[str] = []
        pauses: list[tuple[str | None, str | None]] = []
        l_deps: list[str] = []
        vis_qual = [qf for qf in qualified_facts if _fact_in_effective_window(qf, eff_pt)[0]]
        sat_pool = [cf for cf in confirmed_facts if cf.id in effective_now_ids] + vis_qual
        for _, _, rel, act_f in events:
            l_deps.append(act_f.id)
            if rel == "revoke":
                state = "revoked"
                rev_fact = act_f
            elif rel == "suspend":
                if state != "revoked":
                    state = "suspended"
                    susp_fact = act_f
                    res_conds = [
                        q.text for q in act_f.qualifiers
                        if q.role in {"condition", "prerequisite", "requirement"}
                    ]
            elif rel == "resume":
                if state == "revoked":
                    rejected_relations.append({
                        "actor_id": act_f.id,
                        "relation": "resume",
                        "target_id": decision.id,
                        "reason": "cannot_resume_revoked_decision",
                    })
                    continue
                if state == "suspended" and susp_fact is not None:
                    req_quals = [
                        q for q in susp_fact.qualifiers
                        if q.role in {"condition", "prerequisite", "requirement"}
                    ]
                    if all(_prerequisite_satisfied(rq, [*sat_pool, act_f]) for rq in req_quals):
                        pauses.append((
                            susp_fact.effective_from or susp_fact.occurred_at,
                            act_f.effective_from or act_f.occurred_at,
                        ))
                        state = "active"
                        susp_fact = None
                        res_conds = []
                    else:
                        rejected_relations.append({
                            "actor_id": act_f.id,
                            "relation": "resume",
                            "target_id": decision.id,
                            "reason": "unmet_resume_condition",
                        })
        return state, susp_fact, rev_fact, res_conds, pauses, l_deps

    # Check if any active root was retired by a deleted/hidden successor (M21 anti-resurrection!)
    # and separate already-revoked decisions so a subsequent fresh re-approval does not falsely dispute (M26)!
    retired_unavailable_precursors: list[MemoryFact] = []
    candidate_decisions: list[MemoryFact] = []
    historical_superseded: list[MemoryFact] = []
    revoked_records: list[tuple[MemoryFact, MemoryFact | None, list[str]]] = []
    lifecycle_cache: dict[str, tuple[
        Literal["active", "suspended", "revoked"],
        MemoryFact | None,
        MemoryFact | None,
        list[str],
        list[tuple[str | None, str | None]],
        list[str],
    ]] = {}

    for f in confirmed_facts:
        if f.id in control_only_ids or f.id in expired_exception_ids:
            continue
        if f.id not in effective_now_ids:
            continue
        if f.id in replaced_targets_now:
            historical_superseded.append(f)
            continue
        if f.id in retired_by_hidden_or_deleted_successor or f.id in retired_by_tombstone:
            retired_unavailable_precursors.append(f)
            historical_superseded.append(f)
            continue
        lc = _evaluate_lifecycle(f)
        lifecycle_cache[f.id] = lc
        if lc[0] == "revoked":
            revoked_records.append((f, lc[2], lc[5]))
            historical_superseded.append(f)
            continue
        candidate_decisions.append(f)

    # Separate scoped temporary exceptions (M27) from base decisions
    active_exceptions = [f for f in candidate_decisions if _is_scoped_exemption(f)]
    base_decisions = [f for f in candidate_decisions if f not in active_exceptions]

    # If no active/suspended decisions exist right now:
    if not base_decisions and not active_exceptions:
        if revoked_records:
            last_rev_target, last_rev_actor, rev_deps = revoked_records[-1]
            rev_note = "，之后讨论过恢复，未见重新批准" if any(
                p.proposed_intent == "resume" or "恢复" in p.value for p in proposals
            ) else ""
            return IssueResolution(
                issue_id=issue_id,
                aspect_key=canon_query_aspect,
                scope=norm_query_scope,
                status="revoked",
                current_value=None,
                current_numeric_value=None,
                current_unit=last_rev_target.unit,
                active_fact=last_rev_actor,
                effective_from=last_rev_actor.effective_from if last_rev_actor else None,
                effective_to=None,
                scheduled_future=tuple(scheduled_future),
                proposals=tuple(proposals),
                progress_items=tuple(progress_records),
                historical_facts=tuple(historical_superseded),
                untrusted_historical_facts=tuple(untrusted_historical),
                independent_source_count=count_independent_sources(
                    [last_rev_target, *([last_rev_actor] if last_rev_actor else [])]
                ),
                allow_proactive_use=False,
                allow_condition_alert=False,
                rejected_relations=tuple(rejected_relations),
                dependency_version_ids=tuple(dict.fromkeys([last_rev_target.id, *rev_deps])),
                unrestorable_in_replay=tuple(unrestorable_in_replay),
                summary_cn=f"原决定（{last_rev_target.value}）已取消{rev_note}。",
            )
        if untrusted_historical:
            # M44 / M55 / F5: Unconfirmed-date historical records take precedence over future-scheduled
            # records when no trusted decision is active at `eff_pt`.
            return IssueResolution(
                issue_id=issue_id,
                aspect_key=canon_query_aspect,
                scope=norm_query_scope,
                status="historical_only",
                current_value=None,
                current_numeric_value=None,
                current_unit="",
                active_fact=None,
                effective_from=None,
                effective_to=None,
                proposals=tuple(proposals),
                progress_items=tuple(progress_records),
                historical_facts=tuple(historical_superseded),
                untrusted_historical_facts=tuple(untrusted_historical),
                independent_source_count=count_independent_sources(untrusted_historical),
                allow_proactive_use=False,
                rejected_relations=tuple(rejected_relations),
                unrestorable_in_replay=tuple(unrestorable_in_replay),
                summary_cn="仅核实到原日期未确认的历史记录，当前决定无法确认。",
            )
        if scheduled_future:
            scheduled_future.sort(key=_canonical_fact_order_key)
            nxt = scheduled_future[0]
            return IssueResolution(
                issue_id=issue_id,
                aspect_key=canon_query_aspect,
                scope=norm_query_scope,
                status="future",
                current_value=None,
                current_numeric_value=None,
                current_unit=nxt.unit,
                active_fact=None,
                effective_from=nxt.effective_from,
                effective_to=nxt.effective_to,
                scheduled_future=tuple(scheduled_future),
                proposals=tuple(proposals),
                progress_items=tuple(progress_records),
                historical_facts=tuple(historical_superseded),
                untrusted_historical_facts=tuple(untrusted_historical),
                independent_source_count=count_independent_sources(scheduled_future),
                allow_proactive_use=False,
                rejected_relations=tuple(rejected_relations),
                unrestorable_in_replay=tuple(unrestorable_in_replay),
                summary_cn=f"已约定 {nxt.effective_from} 起按{nxt.value}执行，尚未生效。",
            )
        if retired_unavailable_precursors or has_deleted_successor_tombstone:
            # M21: Deleted/unauthorized successor NEVER resurrects E2, and never discloses deleted meeting!
            last_hist = historical_superseded[-1] if historical_superseded else None
            hist_date = (last_hist.occurred_at or last_hist.effective_from or "")[:10] if last_hist else ""
            msg = (
                f"可核实到 {hist_date} 曾定{last_hist.value}，当前状态无法确认。"
                if last_hist
                else "当前状态无法确认。"
            )
            return IssueResolution(
                issue_id=issue_id,
                aspect_key=canon_query_aspect,
                scope=norm_query_scope,
                status="historical_only",
                current_value=None,
                current_numeric_value=None,
                current_unit=last_hist.unit if last_hist else "",
                active_fact=None,
                effective_from=None,
                effective_to=None,
                proposals=tuple(proposals),
                progress_items=tuple(progress_records),
                historical_facts=tuple(historical_superseded),
                untrusted_historical_facts=tuple(untrusted_historical),
                independent_source_count=count_independent_sources(historical_superseded),
                allow_proactive_use=False,
                rejected_relations=tuple(rejected_relations),
                unrestorable_in_replay=tuple(unrestorable_in_replay),
                summary_cn=msg,
            )
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="proposed_or_unsupported",
            current_value=None,
            current_numeric_value=None,
            current_unit="",
            active_fact=None,
            effective_from=None,
            effective_to=None,
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            untrusted_historical_facts=tuple(untrusted_historical),
            allow_proactive_use=False,
            rejected_relations=tuple(rejected_relations),
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn="当前尚无已确认的现行决定。",
        )

    # Deduplicate corroborating confirmed facts stating the SAME value & scope (supplement / reaffirmation)
    chosen_pool = active_exceptions if active_exceptions else base_decisions
    applied_exception = bool(active_exceptions)

    # Group `chosen_pool` by normalized value + unit + qualifiers signature
    # Also respect `origin in {"manual", "corrected"}`: automatic learned records cannot silently
    # override or freeze an owner manual/corrected card unless strictly newer than the manual anchor!
    manual_in_pool = [f for f in chosen_pool if f.origin in {"manual", "corrected"}]
    if manual_in_pool and len({(_alnum_key(f.value), f.numeric_value, f.unit) for f in manual_in_pool}) == 1:
        anchor_manual = manual_in_pool[-1]
        later_learned_rivals = [
            f for f in chosen_pool
            if f.origin == "learned"
            and (_alnum_key(f.value), f.numeric_value, f.unit) != (_alnum_key(anchor_manual.value), anchor_manual.numeric_value, anchor_manual.unit)
            and not _manual_target_protected(anchor_manual, f)
        ]
        if not later_learned_rivals:
            chosen_pool = manual_in_pool

    distinct_branches: dict[tuple[str, Any, str], list[MemoryFact]] = {}
    for f in chosen_pool:
        v_key = (
            str(f.numeric_value) if f.numeric_value is not None else _alnum_key(f.value),
            f.numeric_value,
            f.unit,
        )
        distinct_branches.setdefault(v_key, []).append(f)

    if len(distinct_branches) > 1:
        # §6.2 & M28 & M45: Multiple mutually exclusive active branches without replacement edge -> DISPUTED!
        conflicting = tuple(sorted((branch[-1] for branch in distinct_branches.values()), key=lambda x: x.id))
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="disputed",
            current_value=None,
            current_numeric_value=None,
            current_unit=conflicting[0].unit,
            active_fact=None,
            effective_from=None,
            effective_to=None,
            scheduled_future=tuple(scheduled_future),
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            historical_facts=tuple(historical_superseded),
            untrusted_historical_facts=tuple(untrusted_historical),
            conflicting_facts=conflicting,
            independent_source_count=count_independent_sources(chosen_pool),
            allow_proactive_use=False,
            allow_condition_alert=False,
            rejected_relations=tuple(rejected_relations),
            dependency_version_ids=tuple(f.id for f in conflicting),
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn="不同记录中的决定值不一致，尚未确认替代关系。",
        )

    corroborating_group = next(iter(distinct_branches.values()))
    winner = corroborating_group[-1]

    # Assemble qualifiers (including `supplement` facts and `inherit_qualifiers_from` check, §6.3 row 1 & 7, M04)
    merged_qualifiers: list[Qualifier] = list(winner.qualifiers)
    conditions_complete = winner.conditions_complete
    dep_ids: list[str] = [f.id for f in corroborating_group]

    if winner.inherit_qualifiers_from:
        inh_src = all_by_id_raw.get(winner.inherit_qualifiers_from)
        if (
            inh_src is None
            or _fact_is_retracted(inh_src, retracted_sources)
            or inh_src.id in retired_by_tombstone
            or (recipient_id is not None and inh_src.recipient_id is not None and inh_src.recipient_id != recipient_id)
        ):
            # §6.3 row 1: "若原证据丢失，不能用“其余不变”重建具体条件"
            conditions_complete = False
        else:
            dep_ids.append(inh_src.id)
            for q in inh_src.qualifiers:
                if q not in merged_qualifiers:
                    merged_qualifiers.append(q)

    # Apply effective `supplement` edges targeting `winner`
    for actor_id, rel, target_id in accepted_edges:
        if rel == "supplement" and target_id == winner.id and actor_id in effective_now_ids:
            sup_f = confirmed_by_id[actor_id]
            dep_ids.append(sup_f.id)
            if not sup_f.conditions_complete:
                conditions_complete = False
            for q in sup_f.qualifiers:
                if q not in merged_qualifiers:
                    merged_qualifiers.append(q)

    # Also collect `qualified` facts (risks, condition updates, supplements) effective up to `eff_pt`
    winner_start = _fact_effective_start(winner)
    relevant_qualified: list[MemoryFact] = []
    for qf in qualified_facts:
        in_win, _ = _fact_in_effective_window(qf, eff_pt)
        if not in_win:
            continue
        targets_of_qf = [c.target for c in qf.changes if c.target]
        if targets_of_qf:
            if winner.id not in targets_of_qf:
                continue
        elif winner_start is not None:
            qf_start = _fact_effective_start(qf)
            if qf_start is not None and qf_start.instant < winner_start.instant:
                # An earlier risk before a newer replacing decision (e.g. E3 before E5) belongs to E2, not E5!
                continue
        relevant_qualified.append(qf)
        dep_ids.append(qf.id)
        if not qf.conditions_complete:
            conditions_complete = False

    # Check if any restrictive supplement targeting `winner` was deleted/retracted without independent backup (M04, §6.3 row 7)
    retracted_req_quals = targets_with_retracted_restrictive_supplement.get(winner.id, set())
    if retracted_req_quals:
        surviving_qual_keys = {
            _alnum_key(q.text)
            for q in (*merged_qualifiers, *(eq for qf in relevant_qualified for eq in qf.qualifiers))
        }
        if not retracted_req_quals.issubset(surviving_qual_keys):
            conditions_complete = False

    exec_state, active_suspend_fact, _, resume_conditions, pause_intervals, lc_deps = lifecycle_cache[winner.id]
    dep_ids.extend(lc_deps)

    if exec_state == "suspended":
        cond_note = f"，恢复条件：{'；'.join(resume_conditions)}" if resume_conditions else "，恢复条件尚未确认"
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="suspended",
            current_value=None,
            current_numeric_value=None,
            current_unit=winner.unit,
            active_fact=None,
            effective_from=active_suspend_fact.effective_from if active_suspend_fact else winner.effective_from,
            effective_to=None,
            qualifiers=tuple(merged_qualifiers),
            suspended_fact=winner,
            resume_conditions=tuple(resume_conditions),
            pause_intervals=tuple(pause_intervals),
            scheduled_future=tuple(scheduled_future),
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            historical_facts=tuple(historical_superseded),
            untrusted_historical_facts=tuple(untrusted_historical),
            independent_source_count=count_independent_sources(corroborating_group),
            allow_proactive_use=False,
            allow_condition_alert=True,
            rejected_relations=tuple(rejected_relations),
            dependency_version_ids=tuple(dict.fromkeys(dep_ids)),
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn=f"原决定（{winner.value}）已暂缓执行{cond_note}。",
        )

    # Check incomplete chapter/deleted qualifier evidence (§4.4, §6.3, M04)
    if not conditions_complete:
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="conditional",
            current_value=None,
            current_numeric_value=None,
            current_unit=winner.unit,
            active_fact=winner,
            effective_from=winner.effective_from,
            effective_to=winner.effective_to,
            qualifiers=tuple(merged_qualifiers),
            unmet_prerequisites=("关键限制条件或原证据不完整，暂停无条件结论",),
            scheduled_future=tuple(scheduled_future),
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            historical_facts=tuple(historical_superseded),
            untrusted_historical_facts=tuple(untrusted_historical),
            independent_source_count=count_independent_sources(corroborating_group),
            allow_proactive_use=False,
            allow_condition_alert=False,
            conditions_complete=False,
            rejected_relations=tuple(rejected_relations),
            dependency_version_ids=tuple(dict.fromkeys(dep_ids)),
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn=f"曾讨论{winner.value}，但关键限定条件未闭合，不能作为无条件执行依据。",
        )

    # Evaluate risks, reconsideration triggers & mandatory prerequisites (M01 E3, M05, M29)
    reconsideration_clauses = [q for q in merged_qualifiers if q.role == "reconsideration"]
    prerequisite_clauses = [q for q in merged_qualifiers if q.role == "prerequisite"]

    active_risks: list[str] = []
    reconsideration_reasons: list[str] = []
    for qf in relevant_qualified:
        q_items = qf.qualifiers or (Qualifier(role="risk", text=qf.value),)
        for eq in q_items:
            if eq.role == "condition_met":
                continue
            risk_label = eq.text or qf.value
            if risk_label and risk_label not in active_risks:
                active_risks.append(risk_label)
            if any(_trigger_matches(rc, eq, qf.value) for rc in reconsideration_clauses):
                if risk_label not in reconsideration_reasons:
                    reconsideration_reasons.append(risk_label)
        for eq in qf.qualifiers:
            if eq.role not in {"risk", "condition_met"} and eq not in merged_qualifiers:
                merged_qualifiers.append(eq)

    unmet_prereqs = [
        pq.text
        for pq in prerequisite_clauses
        if not _prerequisite_satisfied(pq, [*confirmed_facts, *relevant_qualified])
    ]

    # Backfill indicator (§3.4, §7.3, M45): `known_at` occurred on a later calendar day than `effective_from` / `occurred_at`
    is_backfilled = False
    w_eff_pt = parse_time_point(winner.effective_from or winner.occurred_at)
    w_known_pt = parse_time_point(winner.known_at)
    if w_eff_pt is not None and w_known_pt is not None and w_known_pt.date_part > w_eff_pt.date_part:
        is_backfilled = True

    if reconsideration_reasons or unmet_prereqs:
        reasons_joined = "；".join([*reconsideration_reasons, *unmet_prereqs])
        return IssueResolution(
            issue_id=issue_id,
            aspect_key=canon_query_aspect,
            scope=norm_query_scope,
            status="conditional",
            current_value=None,
            current_numeric_value=None,
            current_unit=winner.unit,
            active_fact=winner,
            effective_from=winner.effective_from,
            effective_to=winner.effective_to,
            qualifiers=tuple(merged_qualifiers),
            unmet_prerequisites=tuple(unmet_prereqs),
            active_risks=tuple(active_risks),
            reconsideration_reasons=tuple(reconsideration_reasons),
            pause_intervals=tuple(pause_intervals),
            scheduled_future=tuple(scheduled_future),
            proposals=tuple(proposals),
            progress_items=tuple(progress_records),
            historical_facts=tuple(historical_superseded),
            untrusted_historical_facts=tuple(untrusted_historical),
            independent_source_count=count_independent_sources(corroborating_group),
            allow_proactive_use=False,
            allow_condition_alert=True,
            is_backfilled=is_backfilled,
            conditions_complete=True,
            applied_exception=applied_exception,
            rejected_relations=tuple(rejected_relations),
            dependency_version_ids=tuple(dict.fromkeys(dep_ids)),
            unrestorable_in_replay=tuple(unrestorable_in_replay),
            summary_cn=f"上次定了{winner.value}，需注意前提或复议条件：{reasons_joined}。",
        )

    future_note = ""
    if scheduled_future:
        scheduled_future.sort(key=_canonical_fact_order_key)
        nxt = scheduled_future[0]
        future_note = f"（已约定 {nxt.effective_from} 起改为{nxt.value}）"
    qual_texts = [q.text for q in merged_qualifiers if q.role in {"requirement", "condition", "exception", "scope_note"}]
    qual_note = f"，{'，'.join(qual_texts)}" if qual_texts else ""

    return IssueResolution(
        issue_id=issue_id,
        aspect_key=canon_query_aspect,
        scope=norm_query_scope,
        status="active",
        current_value=winner.value,
        current_numeric_value=winner.numeric_value,
        current_unit=winner.unit,
        active_fact=winner,
        effective_from=winner.effective_from,
        effective_to=winner.effective_to,
        qualifiers=tuple(merged_qualifiers),
        unmet_prerequisites=(),
        active_risks=tuple(active_risks),
        reconsideration_reasons=(),
        pause_intervals=tuple(pause_intervals),
        scheduled_future=tuple(scheduled_future),
        proposals=tuple(proposals),
        progress_items=tuple(progress_records),
        historical_facts=tuple(historical_superseded),
        untrusted_historical_facts=tuple(untrusted_historical),
        independent_source_count=count_independent_sources(corroborating_group),
        allow_proactive_use=True,
        allow_condition_alert=bool(active_risks),
        is_backfilled=is_backfilled,
        conditions_complete=True,
        applied_exception=applied_exception,
        rejected_relations=tuple(rejected_relations),
        dependency_version_ids=tuple(dict.fromkeys(dep_ids)),
        unrestorable_in_replay=tuple(unrestorable_in_replay),
        summary_cn=f"现行按{winner.value}执行{qual_note}{future_note}。",
    )


# ---------------------------------------------------------------------------
# Safe Evidence Rebinding (§10.2, M20)
# ---------------------------------------------------------------------------

_SENTENCE_BOUNDARY_CHARS = "。！？!?\n"
_CLAUSE_PUNCT_CHARS = frozenset("，,。；;：:！？!?、")
_COMPARATOR_RE = re.compile(
    r"大于等于|小于等于|不低于|不高于|不少于|不超过|低于|高于|超过|小于|大于|等于|至少|至多|以内|以上|以下|[<>≤≥=]{1,2}"
)
_UNIT_SCAN_RE = re.compile(
    r"毫克每升|微克每升|克每升|毫克/升|微克/升|克/升|mg/L|mg/l|μg/L|只读副本|个副本|副本|Mbps|mbps|MB/s|mb/s|万元|元|台|套|节点|个月|天|周|月|小时|点|兆|%|％"
)


@dataclass(frozen=True)
class EvidenceRebindResult:
    rebound: bool
    reason: str
    new_quote: str = ""
    new_offset: int = -1
    new_length: int = 0
    new_digest: str = ""
    new_revision: int = 1


def _enclosing_sentence(text: str, start: int, end: int) -> str:
    left = start
    while left > 0 and text[left - 1] not in _SENTENCE_BOUNDARY_CHARS:
        left -= 1
    right = end
    while right < len(text) and text[right] not in _SENTENCE_BOUNDARY_CHARS:
        right += 1
    if right < len(text) and text[right] in "！？!?":
        right += 1
    return text[left:right].strip()


def _punctuation_near_negation_signature(text: str) -> tuple[list[str], bool]:
    """Capture negation/condition clauses WITH adjacent punctuation so '不，改三台' != '不改三台' (§10.2, M20)."""
    no_space = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    is_question = "?" in no_space or "？" in no_space
    # Split into punctuation-delimited subclauses and record negation/condition tokens inside each subclause
    subclauses = re.split(r"([，,。；;：:！？!?])", no_space)
    sigs: list[str] = []
    for part in subclauses:
        if not part:
            continue
        if part in _CLAUSE_PUNCT_CHARS:
            continue
        negs = _NEGATION_TOKENS_RE.findall(part)
        conds = _CONDITION_TOKENS_RE.findall(part)
        if negs or conds:
            # Bind negation/condition directly to the predicate verb/number immediately following it in the same subclause!
            neg_contexts = re.findall(
                r"(?:不|没|未|非|无|别|勿|禁止|严禁|不得|仅限|只限|除非)[^，,。；;：:！？!?]{0,6}",
                part,
            )
            sigs.append("|".join([*negs, *conds, *neg_contexts]))
    return sigs, is_question


def _semantic_signature(text: str) -> dict[str, Any]:
    norm = unicodedata.normalize("NFKC", text)
    neg_sig, is_q = _punctuation_near_negation_signature(norm)
    return {
        "numbers": sorted(_extract_numeric_tokens(norm)),
        "units": sorted(normalize_unit(u) for u in _UNIT_SCAN_RE.findall(norm)),
        "comparators": _COMPARATOR_RE.findall(folded(norm)),
        "dates": _ABSOLUTE_DATE_IN_TEXT_RE.findall(norm) + _RELATIVE_TIME_ONLY_RE.findall(norm),
        "negation_clauses": neg_sig,
        "is_question": is_q,
    }


def rebind_evidence(
    *,
    original_segment_text: str,
    original_quote: str,
    original_offset: int | None = None,
    original_speaker: str | None = None,
    new_segment_text: str,
    new_speaker: str | None = None,
    new_revision: int = 2,
    claim_subject: str = "",
) -> EvidenceRebindResult:
    """Safely rebind an evidence quote across transcript segment edits (§10.2, M20).

    Rebinds ONLY when uniquely locatable AND speaker, numbers, units, comparators, deadlines,
    conditions, subject, and punctuation-scoped negations are 100% invariant.
    """
    if not original_quote or not new_segment_text:
        return EvidenceRebindResult(rebound=False, reason="empty_text", new_revision=new_revision)

    if original_speaker != new_speaker:
        return EvidenceRebindResult(rebound=False, reason="speaker_changed", new_revision=new_revision)

    orig_pos = original_segment_text.find(original_quote) if original_offset is None else original_offset
    if orig_pos < 0:
        orig_pos = 0
    orig_sentence = _enclosing_sentence(original_segment_text, orig_pos, orig_pos + len(original_quote))

    # 1. Check exact substring occurrences first
    exact_positions: list[int] = []
    start_idx = 0
    while True:
        found = new_segment_text.find(original_quote, start_idx)
        if found == -1:
            break
        exact_positions.append(found)
        start_idx = found + 1

    if len(exact_positions) > 1:
        return EvidenceRebindResult(rebound=False, reason="ambiguous_duplicate_match", new_revision=new_revision)

    if len(exact_positions) == 1:
        pos = exact_positions[0]
        new_sentence = _enclosing_sentence(new_segment_text, pos, pos + len(original_quote))
        if _semantic_signature(orig_sentence) != _semantic_signature(new_sentence):
            return EvidenceRebindResult(rebound=False, reason="enclosing_context_changed", new_revision=new_revision)
        return EvidenceRebindResult(
            rebound=True,
            reason="exact_unique_match",
            new_quote=original_quote,
            new_offset=pos,
            new_length=len(original_quote),
            new_digest=_sha256_hex(original_quote),
            new_revision=new_revision,
        )

    # 2. Check whitespace-only normalization match
    orig_nospace = re.sub(r"\s+", "", original_quote)
    ws_spans: list[tuple[int, int]] = []
    # Map non-whitespace character indices back to `new_segment_text`
    non_ws_chars: list[str] = []
    non_ws_offsets: list[int] = []
    for idx, ch in enumerate(new_segment_text):
        if not ch.isspace():
            non_ws_chars.append(ch)
            non_ws_offsets.append(idx)
    joined_non_ws = "".join(non_ws_chars)
    pos_nw = 0
    while orig_nospace:
        found = joined_non_ws.find(orig_nospace, pos_nw)
        if found == -1:
            break
        s_off = non_ws_offsets[found]
        e_off = non_ws_offsets[found + len(orig_nospace) - 1] + 1
        ws_spans.append((s_off, e_off))
        pos_nw = found + 1

    if len(ws_spans) > 1:
        return EvidenceRebindResult(rebound=False, reason="ambiguous_duplicate_match", new_revision=new_revision)
    if len(ws_spans) == 1:
        s_off, e_off = ws_spans[0]
        cand_quote = new_segment_text[s_off:e_off]
        new_sentence = _enclosing_sentence(new_segment_text, s_off, e_off)
        if _semantic_signature(orig_sentence) != _semantic_signature(new_sentence):
            return EvidenceRebindResult(rebound=False, reason="enclosing_context_changed", new_revision=new_revision)
        return EvidenceRebindResult(
            rebound=True,
            reason="whitespace_normalized_match",
            new_quote=cand_quote,
            new_offset=s_off,
            new_length=len(cand_quote),
            new_digest=_sha256_hex(cand_quote),
            new_revision=new_revision,
        )

    # 3. Clause/sentence-level approximate alignment for minor unrelated filler/typo fixes
    candidate_spans: list[tuple[float, int, int]] = []
    for m in re.finditer(r"[^。！？!?\n]+[。！？!?]?", new_segment_text):
        span_text = m.group(0).strip()
        if not span_text:
            continue
        lead_ws = len(m.group(0)) - len(m.group(0).lstrip())
        s_off = m.start() + lead_ws
        e_off = s_off + len(span_text)
        ratio = SequenceMatcher(None, orig_nospace, re.sub(r"\s+", "", span_text)).ratio()
        if ratio >= 0.72:
            candidate_spans.append((ratio, s_off, e_off))

    if not candidate_spans:
        return EvidenceRebindResult(rebound=False, reason="quote_not_locatable", new_revision=new_revision)

    candidate_spans.sort(key=lambda item: item[0], reverse=True)
    if len(candidate_spans) > 1 and (candidate_spans[0][0] - candidate_spans[1][0]) < 0.08:
        return EvidenceRebindResult(rebound=False, reason="ambiguous_duplicate_match", new_revision=new_revision)

    _, best_s, best_e = candidate_spans[0]
    best_quote = new_segment_text[best_s:best_e]
    old_sig = _semantic_signature(original_quote)
    new_sig = _semantic_signature(best_quote)

    if old_sig["negation_clauses"] != new_sig["negation_clauses"] or old_sig["is_question"] != new_sig["is_question"]:
        return EvidenceRebindResult(rebound=False, reason="punctuation_or_negation_changed", new_revision=new_revision)
    if old_sig["numbers"] != new_sig["numbers"]:
        return EvidenceRebindResult(rebound=False, reason="quantity_changed", new_revision=new_revision)
    if old_sig["units"] != new_sig["units"]:
        return EvidenceRebindResult(rebound=False, reason="unit_changed", new_revision=new_revision)
    if old_sig["comparators"] != new_sig["comparators"]:
        return EvidenceRebindResult(rebound=False, reason="comparator_changed", new_revision=new_revision)
    if old_sig["dates"] != new_sig["dates"]:
        return EvidenceRebindResult(rebound=False, reason="deadline_changed", new_revision=new_revision)
    if claim_subject and _contains_token(folded(original_quote), claim_subject) and not _contains_token(folded(best_quote), claim_subject):
        return EvidenceRebindResult(rebound=False, reason="subject_changed", new_revision=new_revision)

    new_sentence = _enclosing_sentence(new_segment_text, best_s, best_e)
    if _semantic_signature(orig_sentence) != _semantic_signature(new_sentence):
        return EvidenceRebindResult(rebound=False, reason="enclosing_context_changed", new_revision=new_revision)

    return EvidenceRebindResult(
        rebound=True,
        reason="minor_non_semantic_edit",
        new_quote=best_quote,
        new_offset=best_s,
        new_length=len(best_quote),
        new_digest=_sha256_hex(best_quote),
        new_revision=new_revision,
    )


def rebind_dependent_claims(
    anchors: Sequence[Mapping[str, Any]],
    updated_segments: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Verify all evidence dependencies of an answer or multi-clause fact (§10.2: all must hold to retain answer)."""
    results: list[dict[str, Any]] = []
    all_valid = True
    for anchor in anchors:
        seg_id = str(anchor.get("segment_id") or "")
        seg = updated_segments.get(seg_id)
        if seg is None or seg.get("transcript_disputed") or seg.get("deleted"):
            all_valid = False
            results.append({"segment_id": seg_id, "rebound": False, "reason": "segment_unavailable"})
            continue
        res = rebind_evidence(
            original_segment_text=str(anchor.get("original_segment_text") or anchor.get("quote") or ""),
            original_quote=str(anchor.get("quote") or ""),
            original_offset=anchor.get("offset"),
            original_speaker=anchor.get("speaker"),
            new_segment_text=str(seg.get("text") or ""),
            new_speaker=seg.get("speaker"),
            new_revision=int(seg.get("revision", 2)),
            claim_subject=str(anchor.get("claim_subject") or ""),
        )
        if not res.rebound:
            all_valid = False
        results.append({
            "segment_id": seg_id,
            "rebound": res.rebound,
            "reason": res.reason,
            "new_quote": res.new_quote,
            "new_offset": res.new_offset,
            "new_length": res.new_length,
            "new_digest": res.new_digest,
            "new_revision": res.new_revision,
        })
    return {
        "valid": all_valid and bool(anchors),
        "requires_reask": not all_valid,
        "anchors": results,
    }


# ---------------------------------------------------------------------------
# Pure User Corrections, Source Invalidation & v10/v11 Compatibility Helpers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CorrectionUndoToken:
    operation_id: str
    action: str
    target_id: str
    scope: str
    prior_revision: int
    expires_at_epoch_s: float
    negative_binding_id: str | None = None


@dataclass(frozen=True)
class CorrectionOutcome:
    applied: bool
    reason: str
    new_revision: int
    negative_binding: NegativeBinding | None = None
    tombstone: InvalidationTombstone | None = None
    undo_token: CorrectionUndoToken | None = None
    affected_ids: tuple[str, ...] = ()


def apply_correction(
    *,
    operation_id: str,
    action: Literal["ignore", "wrong_link", "undo_wrong_link", "revoke_version", "forget_issue"],
    project_id: str,
    target_id: str,
    issue_id: str = "",
    aspect_key: str = "",
    scope: str = "",
    current_revision: int = 1,
    expected_revision: int | None = None,
    feature_key: str = "",
    meeting_id: str | None = None,
    segment_id: str | None = None,
    now_epoch_s: float = 0.0,
    undo_token: CorrectionUndoToken | None = None,
    source_still_valid: bool = True,
    permission_still_valid: bool = True,
) -> CorrectionOutcome:
    """Pure state transition for user correction actions (§8.2, §10.2, M15)."""
    if expected_revision is not None and expected_revision != current_revision:
        return CorrectionOutcome(applied=False, reason="stale_revision", new_revision=current_revision)

    norm_scope = normalize_scope(scope)

    if action == "ignore":
        return CorrectionOutcome(
            applied=True,
            reason="ignored_for_current_meeting",
            new_revision=current_revision,
            affected_ids=(target_id,),
        )

    if action == "wrong_link":
        nb_id = f"nb-{_sha256_hex(f'{operation_id}:{project_id}:{target_id}:{feature_key}')[:16]}"
        nb = NegativeBinding(
            binding_id=nb_id,
            project_id=project_id,
            feature_key=feature_key,
            wrong_target_id=target_id,
            scope=norm_scope,
            source_version=current_revision,
            meeting_id=meeting_id,
            segment_id=segment_id,
            created_at=now_epoch_s,
        )
        token = CorrectionUndoToken(
            operation_id=operation_id,
            action="wrong_link",
            target_id=target_id,
            scope=norm_scope,
            prior_revision=current_revision,
            expires_at_epoch_s=now_epoch_s + UNDO_WINDOW_SECONDS,
            negative_binding_id=nb_id,
        )
        return CorrectionOutcome(
            applied=True,
            reason="wrong_link_recorded",
            new_revision=current_revision + 1,
            negative_binding=nb,
            undo_token=token,
            affected_ids=(target_id,),
        )

    if action == "undo_wrong_link":
        if undo_token is None or undo_token.operation_id != operation_id:
            return CorrectionOutcome(applied=False, reason="invalid_undo_token", new_revision=current_revision)
        if now_epoch_s > undo_token.expires_at_epoch_s:
            return CorrectionOutcome(applied=False, reason="undo_window_expired", new_revision=current_revision)
        if not source_still_valid or not permission_still_valid:
            # §5.3 & §8.2: Never resurrect deleted/unauthorized content via undo!
            return CorrectionOutcome(applied=False, reason="record_changed_cannot_restore", new_revision=current_revision)
        if current_revision != undo_token.prior_revision + 1:
            return CorrectionOutcome(applied=False, reason="concurrent_modification", new_revision=current_revision)
        return CorrectionOutcome(
            applied=True,
            reason="wrong_link_undone",
            new_revision=current_revision + 1,
            affected_ids=(target_id,),
        )

    if action == "revoke_version":
        tb = InvalidationTombstone(
            issue_id=issue_id or target_id,
            aspect_key=aspect_key,
            scope=norm_scope,
            retired_version_ids=(target_id,),
            reason="revoked",
        )
        return CorrectionOutcome(
            applied=True,
            reason="version_revoked",
            new_revision=current_revision + 1,
            tombstone=tb,
            affected_ids=(target_id,),
        )

    if action == "forget_issue":
        # §8.2: Forget is permanent and NEVER returns a false undo token!
        tb = InvalidationTombstone(
            issue_id=issue_id or target_id,
            aspect_key=aspect_key,
            scope=norm_scope,
            retired_version_ids=(target_id,) if target_id and target_id != issue_id else (),
            reason="forgotten",
            meeting_id=meeting_id,
        )
        return CorrectionOutcome(
            applied=True,
            reason="forgotten_permanently",
            new_revision=current_revision + 1,
            tombstone=tb,
            undo_token=None,
            affected_ids=(target_id,),
        )

    return CorrectionOutcome(applied=False, reason="unsupported_action", new_revision=current_revision)


@dataclass(frozen=True)
class InvalidationPlan:
    event_kind: str
    affected_fact_ids: tuple[str, ...]
    affected_issue_keys: tuple[tuple[str, str, str], ...]
    tombstones: tuple[InvalidationTombstone, ...]
    retract_card_ids: tuple[str, ...]


def plan_source_invalidation(
    facts: Sequence[MemoryFact],
    *,
    event_kind: Literal["delete_meeting", "delete_fact", "revoke_permission", "modify_segment", "retire_version"],
    meeting_id: str | None = None,
    segment_ids: AbstractSet[str] = frozenset(),
    fact_ids: AbstractSet[str] = frozenset(),
    invalidated_at: str | None = None,
    grant_epoch: int = 0,
) -> InvalidationPlan:
    """Compute dependency reverse-lookup invalidation plan + anti-resurrection tombstones (§9.4, §10.2, M21)."""
    direct_ids: set[str] = set(fact_ids)
    for f in facts:
        if meeting_id and any(ev.meeting_id == meeting_id for ev in f.evidence):
            if not segment_ids or any(ev.segment_id in segment_ids for ev in f.evidence):
                direct_ids.add(f.id)

    # Propagate to facts that inherited qualifiers from invalidated facts
    cascaded_ids = set(direct_ids)
    changed = True
    while changed:
        changed = False
        for f in facts:
            if f.id not in cascaded_ids and f.inherit_qualifiers_from in cascaded_ids:
                cascaded_ids.add(f.id)
                changed = True

    issue_keys: list[tuple[str, str, str]] = []
    tombstones: list[InvalidationTombstone] = []

    for f in facts:
        if f.id not in cascaded_ids:
            continue
        ikey = (f.issue_id, f.aspect_key, normalize_scope(f.scope))
        if ikey not in issue_keys:
            issue_keys.append(ikey)
        # If `f` had explicitly replaced/revoked older precursors, emit prose-free tombstone on those precursors
        # so physical deletion of `f` NEVER resurrects the retired older value (M21)!
        retired_precursors = tuple(
            chg.target
            for chg in f.changes
            if chg.relation in {"replace", "revoke"} and chg.target
        )
        if retired_precursors and event_kind in {"delete_meeting", "delete_fact", "revoke_permission"}:
            tombstones.append(InvalidationTombstone(
                issue_id=f.issue_id,
                aspect_key=f.aspect_key,
                scope=normalize_scope(f.scope),
                retired_version_ids=retired_precursors,
                successor_removed=True,
                reason="superseded_successor_deleted",
                invalidated_at=invalidated_at,
                grant_epoch=grant_epoch,
            ))

    sorted_affected = tuple(sorted(cascaded_ids))
    return InvalidationPlan(
        event_kind=event_kind,
        affected_fact_ids=sorted_affected,
        affected_issue_keys=tuple(issue_keys),
        tombstones=tuple(tombstones),
        retract_card_ids=sorted_affected,
    )


def adapt_v10_entry(
    entry: Mapping[str, Any],
    *,
    project_id: str,
    initiative_id: str = "",
    issue_id: str = "",
    aspect_key: str = "",
    qualified: bool = True,
    source_root: str = "",
    known_at: str | None = None,
    recipient_id: str | None = None,
) -> MemoryFact | None:
    """Adapt an eligible `v10` (`wb_business_memory_entry`) record into a read-only `MemoryFact` precursor (F2, §11.1).

    Never upgrades `quality_only` trial cards or unconfirmed observations into `confirmed` decisions.
    """
    status = str(entry.get("status") or "active")
    if status in {"forgotten", "unavailable", "disabled"}:
        return None
    origin = str(entry.get("origin") or "learned")
    if entry.get("quality_only") and origin == "learned":
        return None
    text = _clean_text(str(entry.get("text") or ""))
    subject = _clean_text(str(entry.get("subject") or ""))
    raw_key = _clean_text(str(entry.get("key") or ""))
    if not text or not subject or not raw_key:
        return None

    kind_raw = str(entry.get("kind") or "rule")
    kind: FactKind = kind_raw if kind_raw in {"term", "rule", "verification"} else "rule"  # type: ignore[assignment]
    is_manual = origin in {"manual", "corrected"}
    modality: Modality = "confirmed" if (qualified or is_manual) else "proposed"

    canon_aspect = aspect_key or normalize_aspect_key(raw_key, value=text)
    norm_scope = normalize_scope(str(entry.get("scope") or ""))
    resolved_init = _clean_text(initiative_id or subject)
    resolved_issue = _clean_text(issue_id) or f"{_snake_slug(resolved_init)}-{canon_aspect}"

    eff_on = entry.get("effective_on")
    sup_on = entry.get("superseded_on")
    created_ts = entry.get("created_at")
    inferred_known: str | None = known_at
    if inferred_known is None and isinstance(created_ts, (int, float)) and created_ts > 0:
        inferred_known = datetime.fromtimestamp(float(created_ts), tz=_DEFAULT_TZ).isoformat()

    groups = entry.get("groups", ())
    ev_list: list[EvidenceRef] = []
    first_mid = str(entry.get("meeting_id") or "")
    if isinstance(groups, Sequence):
        for g_idx, grp in enumerate(groups):
            if not isinstance(grp, Mapping):
                continue
            g_mid = str(grp.get("meeting_id") or first_mid)
            if not first_mid and g_mid:
                first_mid = g_mid
            for q_idx, q in enumerate(grp.get("quotes", ())):
                if isinstance(q, Mapping):
                    ev_list.append(EvidenceRef(
                        ref=f"v10_{g_idx}_{q_idx}",
                        meeting_id=str(q.get("meeting_id") or g_mid),
                        segment_id=str(q.get("segment_id") or ""),
                        revision=int(q.get("revision", 1)),
                        event_seq=int(q.get("event_seq", 0)),
                        quote_hash=str(q.get("digest") or ""),
                        offset=int(q.get("offset", 0)),
                        length=int(q.get("length", 0)),
                        summary_anchor=q.get("summary_anchor"),
                    ))

    nums = sorted(_extract_numeric_tokens(text))
    num_val: float | int | None = None
    if len(nums) == 1:
        num_val = float(nums[0]) if "." in nums[0] else int(nums[0])
    units_found = _UNIT_SCAN_RE.findall(text)
    unit_val = normalize_unit(units_found[0]) if len(units_found) == 1 else ""

    manual_asserted_ts = 0.0
    if is_manual:
        for raw_ts in (entry.get("asserted_at"), entry.get("updated_at"), entry.get("created_at")):
            if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                manual_asserted_ts = float(raw_ts)
                break
        if manual_asserted_ts <= 0.0 and eff_on:
            eff_pt = parse_time_point(str(eff_on), end_of_day_if_date=True)
            if eff_pt is not None:
                manual_asserted_ts = eff_pt.instant.timestamp()

    return MemoryFact(
        id=str(entry["id"]),
        project_id=project_id,
        initiative_id=resolved_init,
        issue_id=resolved_issue,
        schema_version=0,
        writer_pipeline=WRITER_PIPELINE_V10,
        kind=kind,
        modality=modality,
        scope=norm_scope,
        aspect_key=canon_aspect,
        value=text,
        numeric_value=num_val,
        unit=unit_val,
        qualifiers=(),
        changes=(),
        occurred_at=eff_on,
        effective_from=eff_on,
        effective_to=sup_on,
        known_at=inferred_known,
        time_source="v10_entry",
        time_precision="day" if eff_on else "unknown",
        time_trusted=True,
        has_explicit_effective_window=bool(eff_on),
        source_root=source_root or first_mid or f"v10:{entry['id']}",
        evidence=tuple(ev_list),
        evidence_ids=tuple(e.ref for e in ev_list),
        subject=subject,
        aliases=tuple(_clean_text(str(a)) for a in entry.get("aliases", ()) if _clean_text(str(a))),
        origin=origin if origin in {"learned", "manual", "corrected"} else "learned",  # type: ignore[arg-type]
        pinned=bool(entry.get("pinned", False)),
        asserted_at=manual_asserted_ts,
        recipient_id=recipient_id,
        status=status,
    )


def compute_v10_retirement_patch(
    entry: Mapping[str, Any],
    *,
    relation: Relation,
    effective_date: str,
    successor_id: str,
    partial_or_conditional: bool = False,
) -> dict[str, Any]:
    """Compute `build 93`-compatible retirement patch for `wb_business_memory_entry` (F2, §11.3, M38).

    Strictly emits ONLY stored `status` literals recognized by `build 93` (`active` or `disabled`)
    plus native `superseded_on` (`YYYY-MM-DD`) and `superseded_by`.
    """
    eff_day = str(effective_date or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", eff_day):
        raise ValueError(f"effective_date must start with YYYY-MM-DD, got: {effective_date!r}")

    cur_status = str(entry.get("status") or "active")
    if cur_status in {"forgotten", "unavailable"}:
        return {"status": cur_status}

    if relation == "replace" and not partial_or_conditional:
        # Native `build 93` `_present()` computes `status == "superseded"` dynamically when
        # `status == "active"` and `superseded_on <= as_of`, while preserving pre-switch history!
        patch = {
            "status": "active",
            "superseded_on": eff_day,
            "superseded_by": successor_id,
        }
    elif relation in {"replace", "revoke", "suspend"}:
        # When old v10 format cannot express partial/conditional scope or revocation/suspension,
        # safely retire using native `build 93` `"disabled"` status so old readers never assert it as current!
        patch = {
            "status": "disabled",
            "superseded_on": eff_day,
            "superseded_by": successor_id,
        }
    else:
        patch = {"status": cur_status if cur_status in V10_ALLOWED_STORED_STATUSES else "active"}

    assert patch["status"] in V10_ALLOWED_STORED_STATUSES
    return patch


def select_resolved_ask_cards(
    v10_entries: Sequence[Mapping[str, Any]],
    v11_facts: Sequence[MemoryFact],
    *,
    project_id: str,
    effective_at: str | None = None,
    known_at: str | None = None,
    recipient_id: str | None = None,
    max_cards: int = 3,
    max_card_chars: int = 400,
    tombstones: Sequence[InvalidationTombstone] = (),
    retracted_sources: AbstractSet[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Unify `v10 + v11` resolution by `(issue_id, aspect_key, scope)` BEFORE selecting up to 3 Ask cards (F2, §7.4, M38).

    Guarantees:
    - Old and new versions of the same issue settle into 1 candidate and never compete for multiple slots.
    - Owner `manual` / `corrected` `v10` cards are protected against ungrounded automatic `v11` override.
    - Cards whose full value + scope + qualifiers exceed `max_card_chars` are skipped whole (never truncated!).
    """
    combined: list[MemoryFact] = list(v11_facts)
    v11_target_ids = {chg.target for f in v11_facts for chg in f.changes if chg.target}

    for entry in v10_entries:
        # Match v10 entry to any v11 fact explicitly targeting it so they share the exact `(issue_id, aspect_key, scope)`
        linked_v11 = next(
            (f for f in v11_facts if any(chg.target == entry.get("id") for chg in f.changes)),
            None,
        )
        adapted = adapt_v10_entry(
            entry,
            project_id=project_id,
            initiative_id=linked_v11.initiative_id if linked_v11 else "",
            issue_id=linked_v11.issue_id if linked_v11 else "",
            aspect_key=linked_v11.aspect_key if linked_v11 else "",
            recipient_id=recipient_id,
        )
        if adapted is not None:
            # Skip already superseded v10 entry if its successor is NOT in v11_facts and superseded_on <= effective_at
            if entry.get("superseded_on") and entry.get("id") not in v11_target_ids:
                sup_pt = parse_time_point(str(entry["superseded_on"]))
                q_pt = parse_time_point(effective_at)
                if sup_pt is not None and (q_pt is None or sup_pt.date_part <= q_pt.date_part):
                    continue
            combined.append(adapted)

    buckets: dict[tuple[str, str, str], list[MemoryFact]] = {}
    for f in combined:
        if f.project_id != project_id:
            continue
        bkey = (f.issue_id, f.aspect_key, normalize_scope(f.scope))
        buckets.setdefault(bkey, []).append(f)

    resolved_cards: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for (iss_id, asp_key, sc), group_facts in buckets.items():
        res = resolve_issue(
            group_facts,
            issue_id=iss_id,
            aspect_key=asp_key,
            scope=sc,
            effective_at=effective_at,
            known_at=known_at,
            project_id=project_id,
            purpose="ask",
            recipient_id=recipient_id,
            tombstones=tombstones,
            retracted_sources=retracted_sources,
        )
        if res.status != "active" or res.active_fact is None or not res.current_value:
            continue
        af = res.active_fact
        qual_str = "；".join(q.text for q in res.qualifiers)
        scope_prefix = f"[{sc}] " if sc else ""
        rendered_text = f"{scope_prefix}{af.subject or iss_id}：{res.current_value}"
        if qual_str:
            rendered_text += f"（限定：{qual_str}）"
        if len(rendered_text) > max_card_chars:
            # §7.4: "范围与例外放不下时整张跳过，不截断"
            continue

        is_manual = 1 if af.origin in {"manual", "corrected"} else 0
        is_pinned = 1 if af.pinned else 0
        recency = af.occurred_at or af.effective_from or af.known_at or ""
        card = {
            "id": af.id,
            "issue_id": iss_id,
            "aspect_key": asp_key,
            "scope": sc,
            "subject": af.subject or iss_id,
            "value": res.current_value,
            "qualifiers": [q.to_dict() for q in res.qualifiers],
            "rendered_text": rendered_text,
            "writer_pipeline": af.writer_pipeline,
            "origin": af.origin,
            "effective_from": res.effective_from,
        }
        resolved_cards.append(((is_manual, is_pinned, recency), card))

    resolved_cards.sort(key=lambda item: item[0], reverse=True)
    return [card for _, card in resolved_cards[:max_cards]]


def fact_to_storage_dict(fact: MemoryFact) -> dict[str, Any]:
    """Serialize a parsed `MemoryFact` into the storage dictionary shape expected by `BusinessMemory`."""
    doc = fact.to_dict()
    doc["initiative"] = fact.initiative_id
    if not fact.issue_id_explicit:
        doc["issue_id"] = ""
    if doc.get("kind") == "work_item":
        doc["kind"] = "action_item"
    return doc


# ---------------------------------------------------------------------------
# V3.1 §7.2 & §10.4 In-Meeting Realtime Conflict Reminder & T0-T7 Engine
# ---------------------------------------------------------------------------

_INCOMPLETE_TURN_CUE_RE = re.compile(
    r"(?:但|但是|不过|等一下|等等|稍等|我指的是|我是说|也就是说|或者说|准确说)[，,、….\s]*$|[，,、…—\-]+\s*$"
)
_SELF_CORRECTION_CUE_RE = re.compile(
    r"我说错了|说错了|口误|刚说错|不对[，,\s]*(?:我指|是|应该)|我指的是|我是说|更正一下|撤回刚才|不是生产|不是线上"
)
_EXPLICIT_REDECISION_RE = re.compile(
    r"今天(?:正式|最终|明确|拍板|决定)?(?:改回|改为|改成|调整为|定为|重新批准)|"
    r"方案(?:正式)?作废|原方案作废|之前[^，。；\n]{0,12}作废|本次正式(?:拍板|批准|决定)"
)
_HISTORY_RECALL_ONLY_RE = re.compile(
    r"(?:上次|之前|以前|上回|当时)(?:是不是|是|好像|记得)(?:定|说|提|改)|回顾一下上次"
)
_ACTION_PUSH_CUE_RE = re.compile(
    r"排期|排计划|排班|"
    r"按[^，。；\n]{1,28}(?:排|走|执行|推进|采购|下单|部署|上线|报价|准备|安排|配|配置|下发|录|录入|登记|发|打款|打过去|放行|初始化|跑|清理|处理|实施|办|设)|"
    r"准备(?:上线|部署|采购|下单|报价|发版|排期|放行|下发)|"
    r"安排(?:上线|部署|采购|生产|排期|排班|下发)|"
    r"推进(?:上线|采购|部署|排期)|"
    r"直接(?:签字|放行|配置|下发|跑|打过去|下单|打款|上线|部署|执行|走)|"
    r"签字放行|自动(?:审核)?放行|打过去(?:下单)?|打款(?:下单)?|发招标书|"
    r"(?:策略|保留期|周期|窗口|阈值|上限|参数|集群)[^，。；\n]{0,12}(?:调成|设为|设成|设置成|配置为|改到|定在)|"
    r"改到[^，。；\n]{1,18}(?:直接跑|跑|执行|上线|割接|下发)|"
    r"初始化(?:集群)?|录系统|录入系统"
)
_EXCLUSIVE_OMISSION_RE = re.compile(
    r"(?:只|仅)(?:带|附|交|填|准备|保留|要|需)|不用(?:带|附|交|审核|复核)|跳过(?:审核|复核|审批)"
)
_EXCLUSION_QUALIFIER_TEXT_RE = re.compile(
    r"^(?:不适用|无需|不用|不需要|不含|不附|免除|免交|免于|除外|排除)"
)
_NON_MANDATORY_QUALIFIER_ROLES = frozenset({
    "exclusion",
    "exemption_scope",
    "scope",
    "environment",
    "contract",
    "reconsideration",
    "risk",
})


def _is_mandatory_qualifier(role: str, text: str) -> bool:
    clean = _clean_text(text)
    if not clean:
        return False
    norm_role = _clean_text(role).lower()
    if norm_role in _NON_MANDATORY_QUALIFIER_ROLES:
        return False
    if _EXCLUSION_QUALIFIER_TEXT_RE.search(clean):
        return False
    return not norm_role or norm_role in {"requirement", "condition", "prerequisite", "exception"}
_UPPER_CAP_CUE_RE = re.compile(r"不超(?:过)?|上限|至多|最多|以内|以下|<=|≤")
_LOWER_BOUND_CUE_RE = re.compile(r"不少于|不低于|至少|下限|以上|>=|≥")
_DUAL_MANUAL_POLICY_RE = re.compile(r"双人|多人|人工(?:三级|二级)?(?:复核|审核|审批)")
_SINGLE_AUTO_POLICY_RE = re.compile(r"单人|自动(?:放行|审核|审批)|免审|跳过(?:审批|审核|复核)")
_TOPIC_END_CUE_RE = re.compile(
    r"换个话题|下一个议题|下一项议题|进入下一项|接下来(?:看|聊|讨论|过一下)(?:另一|其他|别的|[A-Za-z0-9\u4e00-\u9fff]{2,12}项目)"
)


def empirical_p95(samples: Sequence[float]) -> float | None:
    """Compute true empirical 95th percentile without summing stage percentiles (§10.4)."""
    if not samples:
        return None
    ordered = sorted(float(x) for x in samples)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 6)


@dataclass(frozen=True)
class LiveSignalEvaluation:
    action: Literal["trigger", "self_corrected", "explicit_redecision", "topic_switched", "silent"]
    alert_kind: AlertKind = "decision_diff"
    can_decide_locally: bool = False
    needs_model_refinement: bool = False
    has_incomplete_cue: bool = False
    headline: str = ""
    summary: str = ""
    reason: str = ""
    spoken_value: str = ""
    spoken_numeric: float | int | None = None


def _extract_candidate_state_fields(candidate: Mapping[str, Any]) -> dict[str, Any]:
    mf0 = next((f for f in (candidate.get("minimal_facts") or ()) if isinstance(f, Mapping)), {})
    cand_incomplete = bool(
        candidate.get("conditions_complete") is False
        or candidate.get("chapter_complete") is False
        or mf0.get("conditions_complete") is False
        or mf0.get("chapter_complete") is False
    )
    rs = candidate.get("resolved_state")
    if isinstance(rs, IssueResolution):
        mandatory_quals = tuple(
            q.text for q in rs.qualifiers if _is_mandatory_qualifier(q.role, q.text)
        )
        return {
            "status": rs.status,
            "current_value": rs.current_value,
            "current_numeric": rs.current_numeric_value,
            "unit": rs.current_unit,
            "allow_proactive_use": rs.allow_proactive_use and not cand_incomplete,
            "allow_condition_alert": rs.allow_condition_alert and not cand_incomplete,
            "unmet_prerequisites": rs.unmet_prerequisites,
            "reconsideration_reasons": rs.reconsideration_reasons,
            "active_risks": rs.active_risks,
            "qualifiers": tuple(q.text for q in rs.qualifiers),
            "mandatory_qualifiers": mandatory_quals,
            "incomplete_evidence": cand_incomplete or not rs.conditions_complete or rs.status == "incomplete_evidence_suspended",
        }
    if isinstance(rs, Mapping):
        status = str(rs.get("status") or "active")
        unmet = tuple(str(x) for x in (rs.get("unmet_prerequisites") or ()))
        recons = tuple(str(x) for x in (rs.get("reconsideration_reasons") or ()))
        risks = tuple(str(x) for x in (rs.get("active_risks") or ()))
        raw_rs_quals = tuple(rs.get("qualifiers") or ())
        quals = tuple(
            str(q.get("text") if isinstance(q, Mapping) else q)
            for q in raw_rs_quals
            if (q.get("text") if isinstance(q, Mapping) else q)
        )
        mandatory_quals = tuple(
            str(q.get("text") if isinstance(q, Mapping) else q)
            for q in raw_rs_quals
            if _is_mandatory_qualifier(
                str(q.get("role") or "") if isinstance(q, Mapping) else "",
                str(q.get("text") if isinstance(q, Mapping) else q),
            )
        )
        rs_incomplete = bool(
            cand_incomplete
            or rs.get("conditions_complete") is False
            or rs.get("chapter_complete") is False
            or status == "incomplete_evidence_suspended"
        )
        return {
            "status": status,
            "current_value": rs.get("current_value", candidate.get("current_value")),
            "current_numeric": rs.get("current_numeric_value", rs.get("numeric_value", candidate.get("numeric_value"))),
            "unit": normalize_unit(str(rs.get("current_unit") or rs.get("unit") or candidate.get("unit") or "")),
            "allow_proactive_use": bool(rs.get("allow_proactive_use", status == "active")) and not rs_incomplete,
            "allow_condition_alert": bool(rs.get("allow_condition_alert", bool(unmet or recons))) and not rs_incomplete,
            "unmet_prerequisites": unmet,
            "reconsideration_reasons": recons,
            "active_risks": risks,
            "qualifiers": quals,
            "mandatory_qualifiers": mandatory_quals,
            "incomplete_evidence": rs_incomplete,
        }
    status_str = rs if isinstance(rs, str) and rs else "active"
    cur_val = candidate.get("current_value", mf0.get("value"))
    cur_num = candidate.get("numeric_value", mf0.get("numeric_value"))
    if cur_num is None and cur_val is not None:
        val_nums = sorted(_extract_numeric_tokens(str(cur_val)))
        if len(val_nums) == 1:
            cur_num = float(val_nums[0]) if "." in val_nums[0] else int(val_nums[0])
    raw_quals = mf0.get("qualifiers") or ()
    quals_text = tuple(
        str(q.get("text") if isinstance(q, Mapping) else q)
        for q in raw_quals
        if (q.get("text") if isinstance(q, Mapping) else q)
    )
    mandatory_quals = tuple(
        str(q.get("text") if isinstance(q, Mapping) else q)
        for q in raw_quals
        if _is_mandatory_qualifier(
            str(q.get("role") or "") if isinstance(q, Mapping) else "",
            str(q.get("text") if isinstance(q, Mapping) else q),
        )
    )
    unmet_from_mf = tuple(
        str(q.get("text"))
        for q in raw_quals
        if isinstance(q, Mapping) and q.get("role") == "prerequisite" and q.get("text")
    )
    recons_from_mf = tuple(
        str(q.get("text"))
        for q in raw_quals
        if isinstance(q, Mapping) and q.get("role") == "reconsideration" and q.get("text")
    )
    is_incomplete = cand_incomplete or status_str == "incomplete_evidence_suspended"
    return {
        "status": status_str,
        "current_value": cur_val,
        "current_numeric": cur_num,
        "unit": normalize_unit(str(candidate.get("unit") or mf0.get("unit") or "")),
        "allow_proactive_use": (status_str == "active") and not is_incomplete,
        "allow_condition_alert": bool(unmet_from_mf or recons_from_mf or mandatory_quals) and not is_incomplete,
        "unmet_prerequisites": unmet_from_mf,
        "reconsideration_reasons": recons_from_mf,
        "active_risks": (),
        "qualifiers": quals_text,
        "mandatory_qualifiers": mandatory_quals,
        "incomplete_evidence": is_incomplete,
    }


def evaluate_live_candidate_signal(
    turn_segments: Sequence[Mapping[str, Any]],
    candidate: Mapping[str, Any],
) -> LiveSignalEvaluation:
    """Deterministic local speech-act & conflict classifier for in-meeting utterances (§7.2 Steps 1-3).

    Guarantees:
    - M11: Trailing environment switch ('我说的是测试环境') or verbal self-correction returns `self_corrected`.
    - M13: Explicit formal re-decision ('今天改回两台，三台作废') returns `explicit_redecision` (stays quiet!).
    - Proposals/questions, historical recall, probable-only homophones, or consistent values return `silent`.
    """
    if not turn_segments:
        return LiveSignalEvaluation(action="silent", reason="empty_segments")
    if candidate.get("already_suppressed"):
        return LiveSignalEvaluation(action="silent", reason="already_suppressed")
    match_level = str(candidate.get("match_level") or "exact")
    if match_level != "exact":
        return LiveSignalEvaluation(action="silent", reason="non_exact_candidate")

    texts = [_clean_text(str(s.get("text") or "")) for s in turn_segments if _clean_text(str(s.get("text") or ""))]
    if not texts:
        return LiveSignalEvaluation(action="silent", reason="blank_text")

    latest_text = texts[-1]
    merged_text = "。".join(texts)
    has_incomplete = bool(_INCOMPLETE_TURN_CUE_RE.search(latest_text))

    # Check topic switch / end in latest segment
    if _TOPIC_END_CUE_RE.search(latest_text) or _TOPIC_CUTOFF_RE.search(latest_text):
        cand_init_name = _clean_text(str(candidate.get("initiative_name") or candidate.get("initiative_id") or ""))
        if not cand_init_name or cand_init_name not in latest_text or _TOPIC_CUTOFF_RE.search(latest_text):
            return LiveSignalEvaluation(action="topic_switched", reason="topic_end_detected")

    cand_scope = normalize_scope(str(candidate.get("scope") or ""))
    latest_envs = _detect_environments(latest_text)

    # Check M11: Environment switch or explicit verbal self-correction in trailing utterance!
    if cand_scope in {"production", "testing", "staging", "development"} and latest_envs and cand_scope not in latest_envs:
        return LiveSignalEvaluation(action="self_corrected", reason="environment_self_corrected")

    state = _extract_candidate_state_fields(candidate)
    active_num = state["current_numeric"]
    active_val = str(state["current_value"] or "")
    active_unit = state["unit"]
    qual_joined_text = f"{active_val} {' '.join(state['qualifiers'])}"
    is_upper_cap = bool(_UPPER_CAP_CUE_RE.search(qual_joined_text))
    is_lower_bound = bool(_LOWER_BOUND_CUE_RE.search(qual_joined_text))

    if _SELF_CORRECTION_CUE_RE.search(latest_text):
        latest_nums = _extract_numeric_tokens(latest_text)
        if latest_envs and cand_scope and cand_scope not in latest_envs:
            return LiveSignalEvaluation(action="self_corrected", reason="scope_self_correction")
        if not latest_nums:
            return LiveSignalEvaluation(action="self_corrected", reason="verbal_self_correction")
        if active_num is not None:
            active_num_f = float(active_num)
            active_num_str_sc = str(int(active_num)) if isinstance(active_num, float) and active_num.is_integer() else str(active_num)
            latest_num_vals = [float(n) for n in latest_nums]
            if (
                active_num_str_sc in latest_nums
                or (is_upper_cap and all(v <= active_num_f for v in latest_num_vals))
                or (is_lower_bound and all(v >= active_num_f for v in latest_num_vals))
            ):
                return LiveSignalEvaluation(action="self_corrected", reason="verbal_self_correction")

    # Check M13: Explicit new decision / voiding old plan -> never block or nag!
    if _EXPLICIT_REDECISION_RE.search(merged_text) and not _PROPOSAL_CUE_RE.search(latest_text):
        return LiveSignalEvaluation(action="explicit_redecision", reason="explicit_new_decision")

    # Pure historical recall stays silent (§7.2 table)
    if _HISTORY_RECALL_ONLY_RE.search(latest_text):
        return LiveSignalEvaluation(action="silent", reason="historical_recall_only")

    pushing_action = bool(_ACTION_PUSH_CUE_RE.search(merged_text))
    is_tentative_proposal = bool(_PROPOSAL_CUE_RE.search(latest_text) and not _FINAL_CONFIRM_CUE_RE.search(latest_text))
    if is_tentative_proposal and not pushing_action and not _REPLACE_CUE_RE.search(latest_text):
        return LiveSignalEvaluation(action="silent", reason="proposal_or_question")

    raw_alert_kind = str(candidate.get("alert_kind") or "decision_diff")
    mapped_alert_map: dict[str, AlertKind] = {
        "numeric_diff": "decision_diff",
        "decision_reversal": "decision_diff",
        "qualifier_omitted": "condition_or_risk",
        "candidate_check": "decision_diff",
    }
    alert_kind: AlertKind = (
        raw_alert_kind  # type: ignore[assignment]
        if raw_alert_kind in ALERT_KINDS
        else mapped_alert_map.get(raw_alert_kind, "decision_diff")
    )
    require_model = bool(
        candidate.get("require_model_refinement")
        or raw_alert_kind == "candidate_check"
        or (is_tentative_proposal and not pushing_action)
    )

    # 0. Disputed / Conflict / Suspended / Incomplete-evidence slots stay strictly silent (M28, M04)
    if (
        state["status"] in {"disputed", "conflict", "suspended", "incomplete_evidence_suspended", "historical_only", "proposed_or_unsupported"}
        or state["incomplete_evidence"]
    ):
        return LiveSignalEvaluation(
            action="silent",
            reason="state_disputed_silent" if state["status"] in {"disputed", "conflict"} else f"state_non_actionable_silent:{state['status']}",
        )

    # 0b. Revoked decision execution guard (M26: stay silent on status acknowledgement, remind on execution push!)
    if state["status"] == "revoked":
        if re.search(r"已经?(?:作废|取消|撤销)|(?:不|暂不|别|停止)(?:下|买|走|发|打款|采购|下单)", merged_text):
            return LiveSignalEvaluation(action="silent", reason="revocation_acknowledged")
        if pushing_action or candidate.get("conflict_detected"):
            can_local = bool(pushing_action and not require_model)
            return LiveSignalEvaluation(
                action="trigger",
                alert_kind="decision_diff",
                can_decide_locally=can_local,
                needs_model_refinement=not can_local,
                has_incomplete_cue=has_incomplete,
                headline="原定案已作废",
                summary="该事项此前已确认作废，尚未见到重新立项批准记录。",
                reason="executing_revoked_decision",
            )
        return LiveSignalEvaluation(action="silent", reason="revoked_no_execution_push")

    # 1. Condition / Reconsideration / Unmet Prerequisite / Qualifier Omitted Reminder
    # Exclusion qualifiers (`role="exclusion"` or negative exclusion notes like "不适用...") are NOT mandatory attachments!
    if (
        raw_alert_kind == "qualifier_omitted"
        and state["qualifiers"]
        and not state["mandatory_qualifiers"]
        and not state["reconsideration_reasons"]
        and not state["unmet_prerequisites"]
        and (not active_val or _alnum_key(active_val) in _alnum_key(merged_text))
    ):
        return LiveSignalEvaluation(action="silent", reason="exclusion_qualifier_not_mandatory")

    exclusive_omission_conflict = bool(
        state["mandatory_qualifiers"]
        and _EXCLUSIVE_OMISSION_RE.search(merged_text)
        and any(_alnum_key(q_txt) and _alnum_key(q_txt) not in _alnum_key(merged_text) for q_txt in state["mandatory_qualifiers"])
    )
    if (
        alert_kind == "condition_or_risk"
        or exclusive_omission_conflict
        or (state["status"] == "conditional" and (state["reconsideration_reasons"] or state["unmet_prerequisites"]))
    ):
        if not state["allow_condition_alert"] and not exclusive_omission_conflict:
            return LiveSignalEvaluation(action="silent", reason="condition_alert_disallowed")
        if not pushing_action and raw_alert_kind != "qualifier_omitted" and not require_model:
            return LiveSignalEvaluation(action="silent", reason="background_mention_only")
        reasons_items = [*state["reconsideration_reasons"], *state["unmet_prerequisites"]] or list(state["mandatory_qualifiers"])
        reasons_str = "；".join(reasons_items)
        can_local = bool((pushing_action or raw_alert_kind == "qualifier_omitted") and not require_model)
        return LiveSignalEvaluation(
            action="trigger",
            alert_kind="condition_or_risk",
            can_decide_locally=can_local,
            needs_model_refinement=not can_local,
            has_incomplete_cue=has_incomplete,
            headline="存在待满足前提或限定要求",
            summary=f"现行定案要求：{reasons_str}。" if reasons_str else f"上次定案含限定条件：{active_val}。",
            reason="condition_or_reconsideration_triggered",
        )

    # 2. Commitment Follow-up Reminder
    if alert_kind == "commitment_followup":
        unconfirmed_deliv = _clean_text(str(candidate.get("unconfirmed_deliverable") or ""))
        if not unconfirmed_deliv or not pushing_action:
            return LiveSignalEvaluation(action="silent", reason="no_dependent_commitment_action")
        local_certain = bool(candidate.get("local_direct_eligible", False))
        return LiveSignalEvaluation(
            action="trigger",
            alert_kind="commitment_followup",
            can_decide_locally=local_certain,
            needs_model_refinement=not local_certain,
            has_incomplete_cue=has_incomplete,
            headline="依赖交付物尚缺完成确认",
            summary=f"当前推进依赖「{unconfirmed_deliv}」，记录中尚未见到完成确认。",
            reason="dependent_deliverable_unconfirmed",
        )

    # 3. Active Decision Difference Reminder (`decision_diff`)
    if state["status"] != "active" or not state["allow_proactive_use"] or not active_val:
        return LiveSignalEvaluation(action="silent", reason=f"state_not_actionable:{state['status']}")

    # Strip leading calendar date prefixes (e.g. "1月6日") before numeric extraction so spoken dates don't pollute counts
    latest_no_date = re.sub(r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]", "", latest_text)
    merged_no_date = re.sub(r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]", "", merged_text)
    spoken_nums = sorted(_extract_numeric_tokens(latest_no_date)) or sorted(_extract_numeric_tokens(merged_no_date))
    active_all_nums = sorted(_extract_numeric_tokens(active_val))

    if active_num is not None and (spoken_nums or not require_model):
        active_num_f = float(active_num)
        active_num_str = str(int(active_num) if isinstance(active_num, float) and active_num.is_integer() else active_num)
        if not spoken_nums:
            if raw_alert_kind not in {"decision_reversal", "numeric_diff"} and not candidate.get("conflict_detected"):
                return LiveSignalEvaluation(action="silent", reason="no_quantity_in_utterance")
        else:
            found_units = [normalize_unit(u) for u in _UNIT_SCAN_RE.findall(merged_no_date)]
            if active_unit and found_units and not any(units_comparable(u, active_unit) for u in found_units):
                return LiveSignalEvaluation(action="silent", reason="incompatible_unit")
            if is_upper_cap and not is_lower_bound:
                diff_nums = [n for n in spoken_nums if float(n) > active_num_f]
            elif is_lower_bound and not is_upper_cap:
                diff_nums = [n for n in spoken_nums if float(n) < active_num_f]
            elif active_num_str in spoken_nums:
                diff_nums = []
            else:
                diff_nums = [n for n in spoken_nums if n != active_num_str]
            if not diff_nums:
                return LiveSignalEvaluation(action="silent", reason="consistent_with_active_value")
            if active_num_str in spoken_nums and ("因为" in merged_text or "由于" in merged_text):
                return LiveSignalEvaluation(action="silent", reason="already_explained_difference")

            spoken_n_str = diff_nums[-1]
            spoken_numeric: float | int = float(spoken_n_str) if "." in spoken_n_str else int(spoken_n_str)
            spoken_display = f"{spoken_n_str}{active_unit}"
            qual_tail = f"（要求：{'；'.join(state['mandatory_qualifiers'])}）" if state["mandatory_qualifiers"] else ""
            unit_explicit_or_clear = not active_unit or any(units_comparable(u, active_unit) for u in found_units) or bool(candidate.get("local_direct_eligible", True))
            can_local = bool(pushing_action and unit_explicit_or_clear and not require_model)
            return LiveSignalEvaluation(
                action="trigger",
                alert_kind="decision_diff",
                can_decide_locally=can_local,
                needs_model_refinement=not can_local,
                has_incomplete_cue=has_incomplete,
                headline="与上次定案不一致",
                summary=f"现行定案为{active_val}{qual_tail}，当前发言按{spoken_display}推进。",
                reason="numeric_decision_conflict",
                spoken_value=spoken_display,
                spoken_numeric=spoken_numeric,
            )

    # Multi-number range / time-window difference (e.g. "凌晨一点至三点" {1, 3} vs "中午十二点" {12})
    multi_num_diff = bool(
        active_num is None
        and len(active_all_nums) >= 2
        and spoken_nums
        and not (set(spoken_nums) <= set(active_all_nums))
    )
    # Policy polarity opposition (e.g. "双人人工复核" vs "单人自动放行")
    policy_polarity_diff = (
        (bool(_DUAL_MANUAL_POLICY_RE.search(qual_joined_text)) and bool(_SINGLE_AUTO_POLICY_RE.search(merged_text)))
        or (bool(_SINGLE_AUTO_POLICY_RE.search(qual_joined_text)) and bool(_DUAL_MANUAL_POLICY_RE.search(merged_text)) and "不" not in merged_text)
    )
    local_diff_signal = bool(
        multi_num_diff
        or policy_polarity_diff
        or candidate.get("conflict_detected")
        or (candidate.get("has_local_diff_signal") and raw_alert_kind in {"decision_reversal", "numeric_diff"})
    )
    if local_diff_signal or require_model:
        if not multi_num_diff and not policy_polarity_diff and _alnum_key(active_val) and _alnum_key(active_val) in _alnum_key(merged_text):
            return LiveSignalEvaluation(action="silent", reason="consistent_with_active_value")
        can_local = bool(local_diff_signal and pushing_action and not require_model)
        return LiveSignalEvaluation(
            action="trigger",
            alert_kind="decision_diff",
            can_decide_locally=can_local,
            needs_model_refinement=not can_local,
            has_incomplete_cue=has_incomplete,
            headline="与上次定案不同",
            summary=f"现行有效定案：{active_val}。",
            reason="textual_policy_conflict",
        )

    return LiveSignalEvaluation(action="silent", reason="no_conflict_signal")


@dataclass
class PendingReminderCandidate:
    reminder_key: tuple[str, str, str, str, str]  # (meeting_id, issue_id, aspect_key, active_version, alert_kind)
    meeting_id: str
    initiative_id: str
    issue_id: str
    aspect_key: str
    scope: str
    active_version: str
    alert_kind: AlertKind
    auth_epoch: int | str
    authorized_local: bool
    authorized_model: bool
    local_only: bool
    display_shared: bool
    can_decide_locally: bool
    needs_model_refinement: bool
    headline: str
    summary: str
    turn_segments: list[dict[str, Any]]
    minimal_facts: list[dict[str, Any]]
    source_refs: list[dict[str, Any]]
    t0_monotonic: float
    t1_monotonic: float
    t2_monotonic: float
    window_opened_at: float
    t3_due_at: float
    hard_cap_t3: float
    t7_monotonic: float | None = None
    refinement_attempts: int = 0
    active_id: str = ""
    raw_active_version: int | str = ""
    wire_alert_kind: str = ""


@dataclass(frozen=True)
class ShownReminderRecord:
    reminder_id: str
    reminder_key: tuple[str, str, str, str, str]
    meeting_id: str
    issue_id: str
    aspect_key: str
    scope: str
    active_version: str
    alert_kind: AlertKind
    auth_epoch: int | str
    t0_monotonic: float
    t1_monotonic: float
    t2_monotonic: float
    t3_monotonic: float
    t4_monotonic: float | None
    t5_monotonic: float | None
    t6_monotonic: float
    retracted_at: float | None = None
    retract_reason: str | None = None


@dataclass(frozen=True)
class ReminderEventRecord:
    meeting_id: str
    issue_id: str
    aspect_key: str
    active_version: str
    alert_kind: AlertKind
    outcome: Literal[
        "published",
        "self_corrected_before_display",
        "dropped_topic_switched",
        "dropped_late_budget",
        "dropped_unauthorized",
        "dropped_model_error_or_timeout",
        "suppressed_by_model",
        "suppressed_duplicate_or_screen_cap",
        "publish_rejected_on_reverify",
    ]
    should_have_reminded: bool
    t0_monotonic: float
    t1_monotonic: float
    t2_monotonic: float
    t3_monotonic: float | None = None
    t4_monotonic: float | None = None
    t5_monotonic: float | None = None
    t6_monotonic: float | None = None
    t7_monotonic: float | None = None
    reminder_id: str | None = None
    model_used: bool = False
    reason: str = ""


class InMeetingReminderCoordinator:
    """Monotonic-clock in-meeting reminder coordinator & T0-T7 budget enforcer (§7.2, §10.4).

    Zero threads, zero `time.sleep`, zero idle SQLite queries: driven deterministically by `clock()`.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        base_stability_seconds: float = DEFAULT_STABILITY_WAIT_SECONDS,
        min_stability_seconds: float = MIN_STABILITY_WAIT_SECONDS,
        max_stability_seconds: float = MAX_STABILITY_WAIT_SECONDS,
        self_correction_seconds: float = SELF_CORRECTION_MIN_SECONDS,
        extension_seconds: float = INCOMPLETE_TURN_EXTENSION_SECONDS,
    ) -> None:
        self._clock = clock
        self.base_stability_seconds = max(min_stability_seconds, min(base_stability_seconds, max_stability_seconds))
        self.min_stability_seconds = min_stability_seconds
        self.max_stability_seconds = max_stability_seconds
        self.self_correction_seconds = self_correction_seconds
        self.extension_seconds = extension_seconds

        self._pending: dict[tuple[str, str, str, str, str], PendingReminderCandidate] = {}
        self._shown_by_meeting: dict[str, dict[str, ShownReminderRecord]] = {}
        self._ignored_keys: set[tuple[str, str, str, str, str]] = set()
        self._published_keys: set[tuple[str, str, str, str, str]] = set()
        self._events: list[ReminderEventRecord] = []
        self._coarse_screen_ms: list[float] = []
        self._all_shown_history: list[ShownReminderRecord] = []
        self.model_refinement_calls: int = 0

    def has_pending(self, meeting_id: str | None = None) -> bool:
        if meeting_id is None:
            return bool(self._pending)
        return any(k[0] == meeting_id for k in self._pending)

    def next_due_monotonic(self, meeting_id: str | None = None) -> float | None:
        dues = [
            (p.t7_monotonic if p.t7_monotonic is not None and p.t7_monotonic < p.t3_due_at else p.t3_due_at)
            for p in self._pending.values()
            if meeting_id is None or p.meeting_id == meeting_id
        ]
        return min(dues) if dues else None

    def record_coarse_screen_duration_ms(self, elapsed_ms: float) -> None:
        self._coarse_screen_ms.append(max(0.0, float(elapsed_ms)))

    def ignore_change(
        self,
        meeting_id: str,
        issue_id: str,
        aspect_key: str,
        active_version: str,
        alert_kind: AlertKind = "decision_diff",
        *,
        retract_fn: Callable[[str, str], Any] | None = None,
    ) -> list[str]:
        """Ignore applies ONLY to `(meeting_id, issue_id, aspect_key, active_version, alert_kind)` (§7.2, M12)."""
        dkey = (meeting_id, issue_id, aspect_key, active_version, alert_kind)
        self._ignored_keys.add(dkey)
        self._pending.pop(dkey, None)
        return self.retract_active_for_meeting(
            meeting_id,
            reason="user_ignored",
            issue_id=issue_id,
            active_version=active_version,
            retract_fn=retract_fn,
        )

    def mark_topic_ended(
        self,
        meeting_id: str,
        *,
        initiative_id: str | None = None,
        issue_id: str | None = None,
        t7_monotonic: float | None = None,
    ) -> None:
        t7 = self._clock() if t7_monotonic is None else float(t7_monotonic)
        for p in self._pending.values():
            if p.meeting_id != meeting_id:
                continue
            if initiative_id is not None and p.initiative_id and p.initiative_id != initiative_id:
                continue
            if issue_id is not None and p.issue_id != issue_id:
                continue
            if p.t7_monotonic is None or t7 < p.t7_monotonic:
                p.t7_monotonic = t7

    def retract_active_for_meeting(
        self,
        meeting_id: str,
        *,
        reason: str,
        issue_id: str | None = None,
        active_version: str | None = None,
        reminder_id: str | None = None,
        retract_fn: Callable[[str, str], Any] | None = None,
    ) -> list[str]:
        """Retract visible reminders and Drop affected pending candidates on revocation/switch/correction."""
        now = self._clock()
        for dkey, p in list(self._pending.items()):
            if p.meeting_id != meeting_id:
                continue
            if issue_id is not None and p.issue_id != issue_id:
                continue
            if active_version is not None and p.active_version != active_version:
                continue
            self._pending.pop(dkey, None)
            if reason in {"self_corrected", "environment_self_corrected", "verbal_self_correction"}:
                self._events.append(ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="self_corrected_before_display",
                    should_have_reminded=False,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    reason=reason,
                ))

        active_map = self._shown_by_meeting.get(meeting_id, {})
        retracted_ids: list[str] = []
        for rid, rec in list(active_map.items()):
            if reminder_id is not None and rid != reminder_id:
                continue
            if issue_id is not None and rec.issue_id != issue_id:
                continue
            if active_version is not None and rec.active_version != active_version:
                continue
            active_map.pop(rid, None)
            updated = ShownReminderRecord(
                **{
                    **rec.__dict__,
                    "retracted_at": now,
                    "retract_reason": reason,
                }
            )
            for idx, hist in enumerate(self._all_shown_history):
                if hist.reminder_id == rid and hist.retracted_at is None:
                    self._all_shown_history[idx] = updated
                    break
            if retract_fn is not None:
                retract_fn(rid, reason)
            retracted_ids.append(rid)
        return retracted_ids

    def ingest_screened_turn(
        self,
        meeting_id: str,
        recent_segments: Sequence[Mapping[str, Any]],
        screen_result: Mapping[str, Any] | None,
        *,
        t0_monotonic: float | None = None,
        t1_monotonic: float | None = None,
        screen_elapsed_ms: float | None = None,
        display_shared: bool = False,
        local_only: bool = False,
        retract_fn: Callable[[str, str], Any] | None = None,
    ) -> list[str]:
        """Ingest finalized utterance(s) and coarse screen output into the bounded stability window."""
        now = self._clock()
        if screen_elapsed_ms is not None:
            self.record_coarse_screen_duration_ms(screen_elapsed_ms)
        if not recent_segments:
            return []

        last_seg = recent_segments[-1]
        seg_t1 = float(t1_monotonic if t1_monotonic is not None else last_seg.get("t1_monotonic", now))
        seg_t0 = float(t0_monotonic if t0_monotonic is not None else last_seg.get("t0_monotonic", seg_t1))
        t2 = now

        latest_text = _clean_text(str(last_seg.get("text") or ""))
        retracted: list[str] = []

        # Check if latest utterance switches topic globally or self-corrects ANY pending/shown item in this meeting!
        if _TOPIC_END_CUE_RE.search(latest_text) or _TOPIC_CUTOFF_RE.search(latest_text):
            new_init = str((screen_result or {}).get("initiative_id") or "")
            for p in list(self._pending.values()):
                if p.meeting_id == meeting_id and (not new_init or p.initiative_id != new_init):
                    if p.t7_monotonic is None:
                        p.t7_monotonic = seg_t1

        latest_envs = _detect_environments(latest_text)
        has_self_corr = bool(_SELF_CORRECTION_CUE_RE.search(latest_text))
        has_redecision = bool(_EXPLICIT_REDECISION_RE.search(latest_text) and not _PROPOSAL_CUE_RE.search(latest_text))

        # Immediate cancellation of pending candidates on 2s self-correction or scope switch (M11: ZERO flash, ZERO model call!)
        for dkey, p in list(self._pending.items()):
            if p.meeting_id != meeting_id:
                continue
            scope_flipped = (
                p.scope in {"production", "testing", "staging", "development"}
                and bool(latest_envs)
                and p.scope not in latest_envs
            )
            if scope_flipped or has_self_corr:
                merged_for_check = [*p.turn_segments, dict(last_seg)]
                # Re-check against simple self-correction / scope mismatch
                if scope_flipped or _SELF_CORRECTION_CUE_RE.search(latest_text):
                    self._pending.pop(dkey, None)
                    self._events.append(ReminderEventRecord(
                        meeting_id=p.meeting_id,
                        issue_id=p.issue_id,
                        aspect_key=p.aspect_key,
                        active_version=p.active_version,
                        alert_kind=p.alert_kind,
                        outcome="self_corrected_before_display",
                        should_have_reminded=False,
                        t0_monotonic=p.t0_monotonic,
                        t1_monotonic=p.t1_monotonic,
                        t2_monotonic=p.t2_monotonic,
                        reason="scope_or_verbal_self_correction_in_window",
                    ))
                    continue
                _ = merged_for_check
            if has_redecision:
                self._pending.pop(dkey, None)

        # Also retract any ALREADY-SHOWN reminder if a later utterance switches scope or makes an explicit new decision (§7.2, M13)
        for rid, rec in list(self._shown_by_meeting.get(meeting_id, {}).items()):
            shown_scope_flipped = (
                rec.scope in {"production", "testing", "staging", "development"}
                and bool(latest_envs)
                and rec.scope not in latest_envs
            )
            if has_redecision:
                retracted.extend(self.retract_active_for_meeting(
                    meeting_id, reason="explicit_new_decision_made", reminder_id=rid, retract_fn=retract_fn
                ))
            elif has_self_corr or shown_scope_flipped:
                retracted.extend(self.retract_active_for_meeting(
                    meeting_id, reason="later_utterance_scope_or_self_correction", reminder_id=rid, retract_fn=retract_fn
                ))

        if not screen_result or display_shared:
            return retracted

        auth_local = bool(screen_result.get("authorized_local", False))
        auth_model = bool(screen_result.get("authorized_model", False)) and not local_only
        if not auth_local and not auth_model:
            return retracted

        raw_epoch = screen_result.get("auth_epoch")
        auth_epoch: int | str = raw_epoch if raw_epoch not in (None, "") else 1
        initiative_id = str(screen_result.get("initiative_id") or "")

        for cand in screen_result.get("candidates") or ():
            if not isinstance(cand, Mapping):
                continue
            issue_id = str(cand.get("issue_id") or "")
            aspect_key = str(cand.get("aspect_key") or "")
            scope = normalize_scope(str(cand.get("scope") or ""))
            raw_active_ver = cand.get("active_version")
            active_ver = str(raw_active_ver) if raw_active_ver not in (None, "") else ""
            active_id = str(cand.get("active_id") or "")
            if not issue_id or not aspect_key or not active_ver:
                continue

            # Merge continuous same-topic segments if already pending
            existing_pending = next(
                (p for k, p in self._pending.items() if k[:4] == (meeting_id, issue_id, aspect_key, active_ver)),
                None,
            )
            turn_segs = (
                [*existing_pending.turn_segments, *(dict(s) for s in recent_segments if s not in existing_pending.turn_segments)]
                if existing_pending is not None
                else [dict(s) for s in recent_segments]
            )

            sig = evaluate_live_candidate_signal(turn_segs, cand)
            if sig.action == "self_corrected":
                if existing_pending is not None:
                    self._pending.pop(existing_pending.reminder_key, None)
                    self._events.append(ReminderEventRecord(
                        meeting_id=meeting_id,
                        issue_id=issue_id,
                        aspect_key=aspect_key,
                        active_version=active_ver,
                        alert_kind=existing_pending.alert_kind,
                        outcome="self_corrected_before_display",
                        should_have_reminded=False,
                        t0_monotonic=existing_pending.t0_monotonic,
                        t1_monotonic=existing_pending.t1_monotonic,
                        t2_monotonic=existing_pending.t2_monotonic,
                        reason=sig.reason,
                    ))
                continue
            if sig.action == "topic_switched":
                self.mark_topic_ended(meeting_id, issue_id=issue_id, t7_monotonic=seg_t1)
                continue
            if sig.action == "explicit_redecision":
                if existing_pending is not None:
                    self._pending.pop(existing_pending.reminder_key, None)
                retracted.extend(self.retract_active_for_meeting(
                    meeting_id, reason="explicit_new_decision", issue_id=issue_id, retract_fn=retract_fn
                ))
                continue
            if sig.action != "trigger":
                continue

            dkey = (meeting_id, issue_id, aspect_key, active_ver, sig.alert_kind)
            if dkey in self._ignored_keys or dkey in self._published_keys or cand.get("already_suppressed"):
                continue

            if existing_pending is not None:
                # M46 Iron Rule: Merging continuous same-topic segments NEVER resets `window_opened_at` or `hard_cap_t3`!
                if sig.has_incomplete_cue:
                    new_due = min(existing_pending.hard_cap_t3, max(existing_pending.t3_due_at, seg_t1 + self.extension_seconds))
                else:
                    new_due = existing_pending.t3_due_at
                existing_pending.turn_segments = turn_segs
                existing_pending.t3_due_at = new_due
                existing_pending.can_decide_locally = sig.can_decide_locally
                existing_pending.needs_model_refinement = sig.needs_model_refinement
                existing_pending.headline = sig.headline
                existing_pending.summary = sig.summary
                existing_pending.auth_epoch = auth_epoch
                existing_pending.authorized_local = auth_local
                existing_pending.authorized_model = auth_model
                existing_pending.local_only = local_only
                if active_id:
                    existing_pending.active_id = active_id
                if raw_active_ver not in (None, ""):
                    existing_pending.raw_active_version = raw_active_ver
            else:
                # Initial window open: cover >= 2.0s self-correction AND base 2.5-3.5s stability wait, hard-capped at +3.5s!
                hard_cap = seg_t1 + self.max_stability_seconds
                base_due = max(seg_t0 + self.base_stability_seconds, seg_t1 + max(self.self_correction_seconds, self.min_stability_seconds))
                if sig.has_incomplete_cue:
                    base_due = max(base_due, seg_t1 + self.max_stability_seconds)
                due_at = min(hard_cap, base_due)
                wire_alert = str(cand.get("alert_kind") or sig.alert_kind)
                self._pending[dkey] = PendingReminderCandidate(
                    reminder_key=dkey,
                    meeting_id=meeting_id,
                    initiative_id=initiative_id,
                    issue_id=issue_id,
                    aspect_key=aspect_key,
                    scope=scope,
                    active_version=active_ver,
                    alert_kind=sig.alert_kind,
                    auth_epoch=auth_epoch,
                    authorized_local=auth_local,
                    authorized_model=auth_model,
                    local_only=local_only,
                    display_shared=display_shared,
                    can_decide_locally=sig.can_decide_locally,
                    needs_model_refinement=sig.needs_model_refinement,
                    headline=sig.headline,
                    summary=sig.summary,
                    turn_segments=turn_segs,
                    minimal_facts=[dict(f) if isinstance(f, Mapping) else f.to_dict() for f in (cand.get("minimal_facts") or ())[:3]],
                    source_refs=[dict(r) for r in (cand.get("source_refs") or ()) if isinstance(r, Mapping)],
                    t0_monotonic=seg_t0,
                    t1_monotonic=seg_t1,
                    t2_monotonic=t2,
                    window_opened_at=seg_t1,
                    t3_due_at=due_at,
                    hard_cap_t3=hard_cap,
                    active_id=active_id,
                    raw_active_version=raw_active_ver if raw_active_ver not in (None, "") else active_ver,
                    wire_alert_kind=wire_alert,
                )

        return retracted

    def drain_due(
        self,
        *,
        publish_fn: Callable[[str, dict[str, Any]], dict[str, Any] | bool | None],
        refine_fn: Callable[[PendingReminderCandidate], Mapping[str, Any] | None] | None = None,
        retract_fn: Callable[[str, str], Any] | None = None,
    ) -> list[ReminderEventRecord]:
        """Process all pending stability candidates that have reached T3 (or early T7 topic end)."""
        now = self._clock()
        due_keys = [
            k for k, p in self._pending.items()
            if now >= p.t3_due_at or (p.t7_monotonic is not None and now >= p.t7_monotonic)
        ]
        produced: list[ReminderEventRecord] = []

        for dkey in due_keys:
            p = self._pending.pop(dkey, None)
            if p is None:
                continue
            t3 = self._clock()

            # 1. Early topic-end check (T7 <= T3) -> discard and count missed!
            if p.t7_monotonic is not None and t3 >= p.t7_monotonic:
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="dropped_topic_switched",
                    should_have_reminded=True,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    t7_monotonic=p.t7_monotonic,
                    reason="topic_ended_before_stability_complete",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            # 2. Deduplication & max-1-active-card per meeting screen cap (§7.2)
            if dkey in self._ignored_keys or dkey in self._published_keys:
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="suppressed_duplicate_or_screen_cap",
                    should_have_reminded=False,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    reason="duplicate_or_ignored",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            if self._shown_by_meeting.get(p.meeting_id):
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="suppressed_duplicate_or_screen_cap",
                    should_have_reminded=False,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    reason="single_active_reminder_screen_cap",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            # 3. Pre-refinement latency budget check (don't waste model tokens if already expired!)
            if (t3 - p.t0_monotonic) > BUDGET_T6_MINUS_T0_MAX_SECONDS or (t3 - p.t1_monotonic) > BUDGET_T6_MINUS_T1_MAX_SECONDS:
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="dropped_late_budget",
                    should_have_reminded=True,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    reason="expired_before_refinement",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            # 4. Step 3: Local direct judgment (M31 zero cloud calls!) vs single bounded model refinement (T4..T5)
            t4: float | None = None
            t5: float | None = None
            model_used = False
            headline = p.headline
            summary = p.summary

            if p.can_decide_locally and p.authorized_local:
                pass
            elif p.needs_model_refinement or not p.authorized_local:
                if not p.authorized_model or p.local_only or refine_fn is None or p.refinement_attempts >= 1:
                    rec = ReminderEventRecord(
                        meeting_id=p.meeting_id,
                        issue_id=p.issue_id,
                        aspect_key=p.aspect_key,
                        active_version=p.active_version,
                        alert_kind=p.alert_kind,
                        outcome="dropped_unauthorized",
                        should_have_reminded=False,
                        t0_monotonic=p.t0_monotonic,
                        t1_monotonic=p.t1_monotonic,
                        t2_monotonic=p.t2_monotonic,
                        t3_monotonic=t3,
                        reason="model_refinement_unauthorized_or_local_only",
                    )
                    self._events.append(rec)
                    produced.append(rec)
                    continue
                p.refinement_attempts += 1
                t4 = self._clock()
                try:
                    verdict = refine_fn(p)
                except Exception as exc:
                    t5 = self._clock()
                    if getattr(exc, "status", None) == 409:
                        rec = ReminderEventRecord(
                            meeting_id=p.meeting_id,
                            issue_id=p.issue_id,
                            aspect_key=p.aspect_key,
                            active_version=p.active_version,
                            alert_kind=p.alert_kind,
                            outcome="dropped_unauthorized",
                            should_have_reminded=False,
                            t0_monotonic=p.t0_monotonic,
                            t1_monotonic=p.t1_monotonic,
                            t2_monotonic=p.t2_monotonic,
                            t3_monotonic=t3,
                            model_used=False,
                            reason=str(exc) or "handoff_reverify_409",
                        )
                        self._events.append(rec)
                        produced.append(rec)
                        continue
                    self.model_refinement_calls += 1
                    rec = ReminderEventRecord(
                        meeting_id=p.meeting_id,
                        issue_id=p.issue_id,
                        aspect_key=p.aspect_key,
                        active_version=p.active_version,
                        alert_kind=p.alert_kind,
                        outcome="dropped_model_error_or_timeout",
                        should_have_reminded=True,
                        t0_monotonic=p.t0_monotonic,
                        t1_monotonic=p.t1_monotonic,
                        t2_monotonic=p.t2_monotonic,
                        t3_monotonic=t3,
                        t4_monotonic=t4,
                        t5_monotonic=t5,
                        model_used=True,
                        reason=type(exc).__name__,
                    )
                    self._events.append(rec)
                    produced.append(rec)
                    continue
                self.model_refinement_calls += 1
                model_used = True
                t5 = self._clock()
                if not verdict or not verdict.get("should_remind"):
                    rec = ReminderEventRecord(
                        meeting_id=p.meeting_id,
                        issue_id=p.issue_id,
                        aspect_key=p.aspect_key,
                        active_version=p.active_version,
                        alert_kind=p.alert_kind,
                        outcome="suppressed_by_model",
                        should_have_reminded=False,
                        t0_monotonic=p.t0_monotonic,
                        t1_monotonic=p.t1_monotonic,
                        t2_monotonic=p.t2_monotonic,
                        t3_monotonic=t3,
                        t4_monotonic=t4,
                        t5_monotonic=t5,
                        model_used=True,
                        reason=str((verdict or {}).get("disposition") or "model_quiet"),
                    )
                    self._events.append(rec)
                    produced.append(rec)
                    continue
                headline = _clean_text(str(verdict.get("headline") or headline))
                summary = _clean_text(str(verdict.get("summary") or summary))

            # 5. Pre-display topic & T0-T7 latency budget verification (§10.4, M46)
            pre_pub_now = self._clock()
            if p.t7_monotonic is not None and pre_pub_now >= p.t7_monotonic:
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="dropped_topic_switched",
                    should_have_reminded=True,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    t4_monotonic=t4,
                    t5_monotonic=t5,
                    t7_monotonic=p.t7_monotonic,
                    model_used=model_used,
                    reason="topic_ended_before_display",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            if (
                (pre_pub_now - p.t0_monotonic) > BUDGET_T6_MINUS_T0_MAX_SECONDS
                or (pre_pub_now - p.t1_monotonic) > BUDGET_T6_MINUS_T1_MAX_SECONDS
                or (pre_pub_now - t3) > BUDGET_T6_MINUS_T3_MAX_SECONDS
            ):
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="dropped_late_budget",
                    should_have_reminded=True,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    t4_monotonic=t4,
                    t5_monotonic=t5,
                    model_used=model_used,
                    reason="latency_budget_exceeded_before_publish",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            reminder_id = f"rem-{_sha256_hex(':'.join(dkey))[:16]}"
            trig_seg = p.turn_segments[-1] if p.turn_segments else {}
            trig_sid = str(trig_seg.get("segment_id") or trig_seg.get("id") or "")
            trig_rev = int(trig_seg.get("revision", 1)) if trig_sid else None
            payload = {
                "id": reminder_id,
                "reminder_id": reminder_id,
                "meeting_id": p.meeting_id,
                "initiative_id": p.initiative_id,
                "issue_id": p.issue_id,
                "aspect_key": p.aspect_key,
                "scope": p.scope,
                "active_id": p.active_id or None,
                "active_version": p.raw_active_version if p.raw_active_version != "" else p.active_version,
                "alert_kind": p.wire_alert_kind or p.alert_kind,
                "auth_epoch": p.auth_epoch,
                "title": headline,
                "headline": headline,
                "body": summary,
                "summary": summary,
                "trigger_segment_id": trig_sid or None,
                "trigger_revision": trig_rev,
                "segment_revisions": {
                    str(s.get("segment_id") or s.get("id") or ""): int(s.get("revision", 1))
                    for s in p.turn_segments
                    if (s.get("segment_id") or s.get("id"))
                },
                "source_refs": p.source_refs,
                "used_model": model_used,
                "model_used": model_used,
            }
            pub_res = publish_fn(p.meeting_id, payload)
            t6 = self._clock()

            pub_accepted = bool(
                pub_res is True
                or (isinstance(pub_res, Mapping) and pub_res.get("published", True) is not False and pub_res.get("status") not in {"rejected", "suppressed", "cancelled"})
            )
            if not pub_accepted:
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="publish_rejected_on_reverify",
                    should_have_reminded=False,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    t4_monotonic=t4,
                    t5_monotonic=t5,
                    model_used=model_used,
                    reason=str(pub_res.get("reason") if isinstance(pub_res, Mapping) else "reverify_failed"),
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            final_rid = str(
                (
                    pub_res.get("reminder_id")
                    or (pub_res.get("reminder") or {}).get("id")
                )
                if isinstance(pub_res, Mapping)
                else ""
            ) or reminder_id

            # Check if render completion `t6` crossed budget or T7 during publish/render!
            if (
                (p.t7_monotonic is not None and t6 >= p.t7_monotonic)
                or (t6 - p.t0_monotonic) > BUDGET_T6_MINUS_T0_MAX_SECONDS
                or (t6 - p.t1_monotonic) > BUDGET_T6_MINUS_T1_MAX_SECONDS
                or (t6 - t3) > BUDGET_T6_MINUS_T3_MAX_SECONDS
            ):
                if retract_fn is not None:
                    retract_fn(final_rid, "render_exceeded_budget")
                rec = ReminderEventRecord(
                    meeting_id=p.meeting_id,
                    issue_id=p.issue_id,
                    aspect_key=p.aspect_key,
                    active_version=p.active_version,
                    alert_kind=p.alert_kind,
                    outcome="dropped_late_budget" if (p.t7_monotonic is None or t6 < p.t7_monotonic) else "dropped_topic_switched",
                    should_have_reminded=True,
                    t0_monotonic=p.t0_monotonic,
                    t1_monotonic=p.t1_monotonic,
                    t2_monotonic=p.t2_monotonic,
                    t3_monotonic=t3,
                    t4_monotonic=t4,
                    t5_monotonic=t5,
                    t7_monotonic=p.t7_monotonic,
                    model_used=model_used,
                    reason="render_t6_exceeded_budget",
                )
                self._events.append(rec)
                produced.append(rec)
                continue

            self._published_keys.add(dkey)
            shown = ShownReminderRecord(
                reminder_id=final_rid,
                reminder_key=dkey,
                meeting_id=p.meeting_id,
                issue_id=p.issue_id,
                aspect_key=p.aspect_key,
                scope=p.scope,
                active_version=p.active_version,
                alert_kind=p.alert_kind,
                auth_epoch=p.auth_epoch,
                t0_monotonic=p.t0_monotonic,
                t1_monotonic=p.t1_monotonic,
                t2_monotonic=p.t2_monotonic,
                t3_monotonic=t3,
                t4_monotonic=t4,
                t5_monotonic=t5,
                t6_monotonic=t6,
            )
            self._shown_by_meeting.setdefault(p.meeting_id, {})[final_rid] = shown
            self._all_shown_history.append(shown)

            rec = ReminderEventRecord(
                meeting_id=p.meeting_id,
                issue_id=p.issue_id,
                aspect_key=p.aspect_key,
                active_version=p.active_version,
                alert_kind=p.alert_kind,
                outcome="published",
                should_have_reminded=True,
                t0_monotonic=p.t0_monotonic,
                t1_monotonic=p.t1_monotonic,
                t2_monotonic=p.t2_monotonic,
                t3_monotonic=t3,
                t4_monotonic=t4,
                t5_monotonic=t5,
                t6_monotonic=t6,
                reminder_id=final_rid,
                model_used=model_used,
                reason="displayed_within_budget",
            )
            self._events.append(rec)
            produced.append(rec)

        return produced

    def telemetry_snapshot(self) -> dict[str, Any]:
        """Report honest paired T0-T7 latencies & arrival ratios without summing stage percentiles (§10.4, §12.3)."""
        t6_t0 = [s.t6_monotonic - s.t0_monotonic for s in self._all_shown_history]
        t6_t1 = [s.t6_monotonic - s.t1_monotonic for s in self._all_shown_history]
        t6_t3 = [s.t6_monotonic - s.t3_monotonic for s in self._all_shown_history]

        should_events = [e for e in self._events if e.should_have_reminded]
        denom = len(should_events)
        valid_shown_events = [
            s for s in self._all_shown_history
            if s.retract_reason not in {"later_utterance_scope_or_self_correction", "wrong_link"}
        ]

        def _arrived_within(limit_s: float) -> float | None:
            if denom == 0:
                return None
            hits = sum(1 for s in valid_shown_events if (s.t6_monotonic - s.t0_monotonic) <= limit_s)
            return round(hits / denom, 6)

        flash_retracts = [
            s for s in self._all_shown_history
            if s.retracted_at is not None
            and (s.retracted_at - s.t6_monotonic) <= FLASH_OBSERVATION_WINDOW_SECONDS
            and s.retract_reason in {"later_utterance_scope_or_self_correction", "wrong_link", "transcript_revised"}
        ]
        false_positives = [
            s for s in self._all_shown_history
            if s.retract_reason in {"later_utterance_scope_or_self_correction", "wrong_link", "transcript_revised"}
        ]

        return {
            "coarse_screen_p95_ms": empirical_p95(self._coarse_screen_ms),
            "t6_minus_t0_p95_s": empirical_p95(t6_t0),
            "t6_minus_t1_p95_s": empirical_p95(t6_t1),
            "t6_minus_t3_p95_s": empirical_p95(t6_t3),
            "total_should_remind_events": denom,
            "displayed_count": len(self._all_shown_history),
            "arrived_within_3s_ratio": _arrived_within(3.0),
            "arrived_within_5s_ratio": _arrived_within(5.0),
            "arrived_within_6s_ratio": _arrived_within(6.0),
            "self_corrected_zero_flash_count": sum(1 for e in self._events if e.outcome == "self_corrected_before_display"),
            "dropped_late_count": sum(1 for e in self._events if e.outcome == "dropped_late_budget"),
            "dropped_topic_switched_count": sum(1 for e in self._events if e.outcome == "dropped_topic_switched"),
            "dropped_unauthorized_count": sum(1 for e in self._events if e.outcome == "dropped_unauthorized"),
            "dropped_model_error_count": sum(1 for e in self._events if e.outcome == "dropped_model_error_or_timeout"),
            "retracted_after_display_count": sum(1 for s in self._all_shown_history if s.retracted_at is not None),
            "flash_retracted_within_5s_count": len(flash_retracts),
            "flash_retraction_rate": round(len(flash_retracts) / len(self._all_shown_history), 6) if self._all_shown_history else 0.0,
            "false_positive_count": len(false_positives),
            "model_refinement_calls": self.model_refinement_calls,
            "events": list(self._events),
        }


@dataclass(frozen=True)
class ReminderStreamState:
    """Client/session subscription state machine for M52 out-of-order, gap, pagination & switch safety."""

    active_meeting_id: str
    auth_epoch: int | str
    last_contiguous_seq: int = 0
    visible_cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    retracted_revisions: dict[str, int] = field(default_factory=dict)
    gap_detected: bool = False
    needs_backfill_from_seq: int | None = None
    transcript_page_offset: int = 0


def reconcile_reminder_stream_events(
    state: ReminderStreamState,
    events: Sequence[Mapping[str, Any]],
    *,
    switch_to_meeting_id: str | None = None,
    new_auth_epoch: int | str | None = None,
    manual_page_offset: int | None = None,
    backfill_complete: bool = False,
) -> ReminderStreamState:
    """Pure reducer for M52: meeting switch, epoch fencing, event gap backfill, pagination & out-of-order retractions."""
    cur_mid = state.active_meeting_id
    cur_epoch = state.auth_epoch
    last_seq = state.last_contiguous_seq
    visible = dict(state.visible_cards)
    retracted_revs = dict(state.retracted_revisions)
    gap_detected = state.gap_detected
    backfill_from = state.needs_backfill_from_seq
    page_offset = state.transcript_page_offset if manual_page_offset is None else int(manual_page_offset)

    # Meeting switch immediately clears old meeting's cards and resets stream cursor for the new meeting!
    if switch_to_meeting_id is not None and switch_to_meeting_id != cur_mid:
        cur_mid = switch_to_meeting_id
        last_seq = 0
        visible = {}
        retracted_revs = {}
        gap_detected = False
        backfill_from = None
        page_offset = 0

    # Epoch bump (e.g. permission revoked or switched to local-only) clears unverified cached cards immediately!
    if new_auth_epoch is not None and new_auth_epoch != cur_epoch:
        if isinstance(cur_epoch, int) and isinstance(new_auth_epoch, int):
            if new_auth_epoch > cur_epoch:
                cur_epoch = new_auth_epoch
                visible = {}
            else:
                return state
        else:
            cur_epoch = new_auth_epoch
            visible = {}

    if backfill_complete and gap_detected:
        gap_detected = False
        backfill_from = None

    for ev in events:
        ev_mid = str(ev.get("meeting_id") or "")
        if ev_mid != cur_mid:
            # M52: Old meeting events NEVER leak into new meeting!
            continue
        raw_ev_epoch = ev.get("auth_epoch", cur_epoch)
        ev_kind = str(ev.get("kind") or "")
        rid = str(ev.get("reminder_id") or "")
        rev = int(ev.get("revision", 1))
        seq = int(ev.get("event_seq", 0))

        # Retraction events ALWAYS apply even across epochs or gaps so revocations are never missed!
        if ev_kind == "reminder.retracted" and rid:
            prev_ret = retracted_revs.get(rid, 0)
            if rev >= prev_ret:
                retracted_revs[rid] = rev
            cur_card = visible.get(rid)
            if cur_card is not None and int(cur_card.get("revision", 1)) <= rev:
                visible.pop(rid, None)

        epoch_stale = (
            raw_ev_epoch < cur_epoch
            if isinstance(raw_ev_epoch, int) and isinstance(cur_epoch, int)
            else raw_ev_epoch != cur_epoch
        )
        if epoch_stale:
            # Stale epoch publish/cache cannot display!
            continue

        if seq > 0:
            if last_seq > 0 and seq > last_seq + 1 and not backfill_complete:
                # Sequence gap detected! Freeze unverified cached display until gap is backfilled (§9.4, M52).
                gap_detected = True
                if backfill_from is None:
                    backfill_from = last_seq
                visible = {}
            if not gap_detected and seq == last_seq + 1:
                last_seq = seq
            elif last_seq == 0 and not gap_detected:
                last_seq = seq
            elif backfill_complete and seq > last_seq:
                last_seq = seq

        if ev_kind == "reminder.published" and rid and not gap_detected:
            # Out-of-order protection: if a retraction with `rev >= publish.rev` already arrived, drop stale card!
            if retracted_revs.get(rid, 0) >= rev:
                continue
            existing = visible.get(rid)
            if existing is not None and int(existing.get("revision", 1)) >= rev:
                continue
            # Enforce single highlighted active card per meeting
            visible = {rid: {**dict(ev), "revision": rev}}

    return ReminderStreamState(
        active_meeting_id=cur_mid,
        auth_epoch=cur_epoch,
        last_contiguous_seq=last_seq,
        visible_cards=visible,
        retracted_revisions=retracted_revs,
        gap_detected=gap_detected,
        needs_backfill_from_seq=backfill_from,
        transcript_page_offset=page_offset,
    )


__all__ = [
    "DEFAULT_CONTEXT_MAX_BYTES",
    "EVOLUTION_FLAG_ENV",
    "FACT_KINDS",
    "IMMEDIATE_TURN_CONTINUITY_SECONDS",
    "MATCH_LEVELS",
    "MAX_CONTEXT_CANDIDATES",
    "MODALITIES",
    "PROGRESS_STAGES",
    "QUALIFIER_ROLES",
    "RECORD_KIND_FACT",
    "RECORD_KIND_FACT_JOB",
    "RECORD_KIND_ISSUE",
    "RECORD_KIND_LOOKUP",
    "RELATIONS",
    "RESOLUTION_STATUSES",
    "SCHEMA_VERSION_V11",
    "SOFT_CONTEXT_WINDOW_SECONDS",
    "TIME_PRECISIONS",
    "UNDO_WINDOW_SECONDS",
    "V10_ALLOWED_STORED_STATUSES",
    "V11ChangeDraft",
    "V11ExtractionEnvelope",
    "V11FactDraft",
    "V11PrecursorHintDraft",
    "V11QualifierDraft",
    "V11WorkItemDraft",
    "V11_EXTRACTION_SYSTEM",
    "WRITER_PIPELINE_V10",
    "WRITER_PIPELINE_V11",
    "CandidateHit",
    "CandidateSelectionResult",
    "ContextCatalogResult",
    "ContextTargetBinding",
    "CorrectionOutcome",
    "CorrectionUndoToken",
    "EvidenceRebindResult",
    "EvidenceRef",
    "ExcludedCandidate",
    "FactChange",
    "FactKind",
    "FactParseOutcome",
    "InvalidationPlan",
    "InvalidationTombstone",
    "IssueResolution",
    "LookupTarget",
    "MatchLevel",
    "MemoryFact",
    "Modality",
    "NegativeBinding",
    "ParsedTime",
    "PrecursorHint",
    "ProgressRecord",
    "Qualifier",
    "QualifierRole",
    "Relation",
    "ResolutionStatus",
    "StrippedRelation",
    "TimePrecision",
    "TopicTurn",
    "WorkItemFields",
    "adapt_v10_entry",
    "apply_correction",
    "build_context",
    "compute_v10_retirement_patch",
    "count_independent_sources",
    "is_evolution_enabled",
    "normalize_aspect_key",
    "normalize_scope",
    "normalize_unit",
    "parse_time_point",
    "parse_v11_candidates",
    "phonetic_skeleton_variants",
    "plan_source_invalidation",
    "rebind_dependent_claims",
    "rebind_evidence",
    "reconcile_reminder_stream_events",
    "resolve_issue",
    "resolve_source_root",
    "select_candidates",
    "select_resolved_ask_cards",
    "toneless_pinyin_variants",
    "units_comparable",
    "ALERT_KINDS",
    "AlertKind",
    "BUDGET_T6_MINUS_T0_MAX_SECONDS",
    "BUDGET_T6_MINUS_T1_MAX_SECONDS",
    "BUDGET_T6_MINUS_T3_MAX_SECONDS",
    "COARSE_SCREEN_BUDGET_MS",
    "DEFAULT_STABILITY_WAIT_SECONDS",
    "FLASH_OBSERVATION_WINDOW_SECONDS",
    "INCOMPLETE_TURN_EXTENSION_SECONDS",
    "InMeetingReminderCoordinator",
    "LiveSignalEvaluation",
    "MAX_STABILITY_WAIT_SECONDS",
    "MIN_STABILITY_WAIT_SECONDS",
    "PendingReminderCandidate",
    "ReminderEventRecord",
    "ReminderStreamState",
    "SELF_CORRECTION_MIN_SECONDS",
    "ShownReminderRecord",
    "empirical_p95",
    "evaluate_live_candidate_signal",
    "fact_to_storage_dict",
]
