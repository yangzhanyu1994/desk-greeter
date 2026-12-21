"""DeskGreeter 内置行业人设一键预设。

提供 5 套可直接启用的行业模板：
- smart_home: 智能家居体验店
- retail: 零售体验店
- cafe: 咖啡烘焙
- studio: 工作室展厅
- study_clinic: 自习室诊所

所有文本严禁包含 Emoji，确保松果 CAM 板载字体正常渲染。
"""

from __future__ import annotations

import copy
from typing import Any

from greeter.storage import GreeterStorage

DEFAULT_VOICE = "builtin:zh-female-bright"

PRESETS: dict[str, dict[str, Any]] = {
    "smart_home": {
        "id": "smart_home",
        "label": "智能家居体验店",
        "shop_name": "Aqara智能家居门店",
        "welcome_message": "您好，欢迎来到 Aqara 智能家居门店！想了解智能门锁、窗帘电机还是全屋灯光方案？",
        "status_label": "营业中 · 智能导购在线",
        "business_hours": "周一至周日 10:00 - 21:00",
        "address": "智能家居体验馆一层展厅",
        "contact_note": "如需预约免费上门勘测、全屋定制报价或售后安装，请扫码联系店长或留下联系方式。",
        "voice": DEFAULT_VOICE,
        "faq": [
            {"q": "支持哪些智能家居生态接入？", "a": "主流产品支持 Apple Home、米家或 Matter 生态联动，具体兼容性可按型号为您核对。"},
            {"q": "可以预约免费上门勘测吗？", "a": "可以预约免费上门勘测与全屋方案设计，请留下姓名、联系方式和户型信息，店长会尽快对接。"},
            {"q": "安装和质保政策怎么算？", "a": "具体安装费用、上门周期及质保年限以产品型号与门店合同为准，如需确认可通知店长为您核实。"},
            {"q": "展厅可以现场体验实物吗？", "a": "欢迎现场体验智能门锁、人体存在传感器、窗帘联动与情景面板灯光场景。"},
        ],
        "prompt_rules": "严格区分单品标价与全屋定制报价；遇到全屋改造、户型搭配或上门安装类需求时，积极引导访客留资预约店长上门勘测；严禁私自承诺折扣、赠品与安装工期。",
        "sample_catalog": [
            {
                "name": "智能门锁 D200i",
                "aliases": "门锁,人脸门锁,D200i,智能锁",
                "category": "智能安防",
                "price": "待确认",
                "stock_status": "在售",
                "highlights": "黑色磨砂竖长面板，支持人脸识别与多种开锁方式，适合入户门现场体验",
                "enabled": True,
            },
            {
                "name": "人体存在传感器 FP2",
                "aliases": "存在传感器,人体传感器,FP2,毫米波",
                "category": "传感联动",
                "price": "待确认",
                "stock_status": "在售",
                "highlights": "白色小巧方形圆角机身，可旋转磁吸底座，支持分区存在检测与灯光联动",
                "enabled": True,
            },
            {
                "name": "智能窗帘伴侣 E1",
                "aliases": "窗帘电机,窗帘伴侣,E1,轨道电机",
                "category": "智能窗帘",
                "price": "待确认",
                "stock_status": "在售",
                "highlights": "白色柱状机身配双挂钩夹具，免改轨道快速挂装，支持定时与语音开合",
                "enabled": True,
            },
            {
                "name": "智能墙壁开关 H1（零火版）",
                "aliases": "墙壁开关,H1,零火开关,智能开关",
                "category": "全屋灯光",
                "price": "待确认",
                "stock_status": "在售",
                "highlights": "86 型方框按键面板，极简哑光质感，多键可选，需结合现场零火线确认",
                "enabled": True,
            },
            {
                "name": "智能情景面板 S1 Plus",
                "aliases": "情景面板,中控屏,S1 Plus,S1,触控面板",
                "category": "中控面板",
                "price": "待确认",
                "stock_status": "紧张",
                "highlights": "横屏彩色触控玻璃面板，深灰窄边框，可集中控制灯光、窗帘与全屋场景",
                "enabled": True,
            },
        ],
    },
    "retail": {
        "id": "retail",
        "label": "零售体验店",
        "shop_name": "XX 生活体验店",
        "welcome_message": "您好，欢迎光临！请问想了解哪款产品或当前活动？",
        "status_label": "营业中 / 欢迎咨询",
        "business_hours": "周一至周日 10:00 - 21:00",
        "address": "示例路 88 号一层 102 室",
        "contact_note": "如需大宗采购、调货或售后，请扫码添加店长微信或留下联系方式。",
        "voice": DEFAULT_VOICE,
        "faq": [
            {"q": "支持哪些支付方式？", "a": "支持微信、支付宝及银联刷卡支付。"},
            {"q": "可以开具发票吗？", "a": "可以开具电子普通发票，请联系店长登记抬头。"},
            {"q": "七天无理由退换吗？", "a": "商品未拆封且影响二次销售前，七天内凭小票可咨询店长办理。"},
        ],
        "prompt_rules": "重点引导顾客体验热门单品；遇到库存缺货或大单议价时，主动记录顾客联系方式通知店长。",
        "sample_catalog": [
            {
                "name": "便携保温杯 450ml",
                "aliases": "保温杯,随行杯,水杯",
                "category": "日用百货",
                "price": "89元",
                "stock_status": "在售",
                "highlights": "316 不锈钢内胆，6 小时保温保冷，多色可选",
                "enabled": True,
            },
            {
                "name": "桌面静音香薰机",
                "aliases": "香薰机,加湿香薰,香氛",
                "category": "家居好物",
                "price": "159元",
                "stock_status": "在售",
                "highlights": "柔和夜灯，三档定时喷雾，适合卧室与办公桌",
                "enabled": True,
            },
            {
                "name": "无线充电折叠台灯",
                "aliases": "台灯,护眼灯,充电台灯",
                "category": "数码配件",
                "price": "199元",
                "stock_status": "紧张",
                "highlights": "三档色温无级调光，底座支持手机无线快充",
                "enabled": True,
            },
            {
                "name": "礼盒装棉麻帆布袋",
                "aliases": "帆布袋,托特包,伴手礼",
                "category": "礼品周边",
                "price": "49元",
                "stock_status": "在售",
                "highlights": "加厚耐磨面料，内含独立拉链袋，支持满额加购",
                "enabled": True,
            },
        ],
    },
    "cafe": {
        "id": "cafe",
        "label": "咖啡烘焙",
        "shop_name": "XX 街角咖啡烘焙",
        "welcome_message": "欢迎光临！今天想来一杯手冲、拿铁，还是看看刚烘焙好的豆子？",
        "status_label": "现烘营业中",
        "business_hours": "周一至周五 08:00 - 20:00，周末 09:00 - 21:00",
        "address": "示例巷 16 号街角铺",
        "contact_note": "如需预订整批挂耳、企业茶歇或包场，请扫码联系主理人。",
        "voice": DEFAULT_VOICE,
        "faq": [
            {"q": "可以换燕麦奶或去冰吗？", "a": "可以按菜单备注调整温度、糖度或植物奶，具体加价以门店商品表为准。"},
            {"q": "咖啡豆可以帮忙磨粉吗？", "a": "购买整袋豆子可免费代磨，请告知冲煮器具类型。"},
            {"q": "有提供 Wi-Fi 和插座吗？", "a": "店内靠窗座位提供插座与免费 Wi-Fi，密码请见吧台卡片。"},
        ],
        "prompt_rules": "回答风味与饮品搭配时简洁友好；涉及过敏原、大宗茶歇报价或包场时间时，记录需求并通知店主。",
        "sample_catalog": [
            {
                "name": "招牌拿铁（中杯）",
                "aliases": "拿铁,Latte,奶咖",
                "category": "意式咖啡",
                "price": "26元",
                "stock_status": "在售",
                "highlights": "中深烘坚果黑巧风味，可选冷热与少糖",
                "enabled": True,
            },
            {
                "name": "美式咖啡（中杯）",
                "aliases": "美式,冰美式,黑咖",
                "category": "意式咖啡",
                "price": "20元",
                "stock_status": "在售",
                "highlights": "干净明亮柑橘尾韵，提神不涩口",
                "enabled": True,
            },
            {
                "name": "埃塞水洗耶加雪菲手冲",
                "aliases": "手冲,耶加雪菲,单品咖啡",
                "category": "手冲单品",
                "price": "38元",
                "stock_status": "在售",
                "highlights": "白花与柠檬香气，适合热饮慢慢品尝",
                "enabled": True,
            },
            {
                "name": "精品挂耳礼盒（10包）",
                "aliases": "挂耳,咖啡豆,礼盒",
                "category": "零售豆袋",
                "price": "68元",
                "stock_status": "在售",
                "highlights": "当周新鲜烘焙，含 3 种风味组合，适合送礼",
                "enabled": True,
            },
        ],
    },
    "studio": {
        "id": "studio",
        "label": "工作室展厅",
        "shop_name": "XX 设计工作室展厅",
        "welcome_message": "您好，欢迎来到展厅！我可以为您介绍展品、服务方案或帮您预约负责人。",
        "status_label": "预约接待中",
        "business_hours": "周二至周日 10:00 - 18:30（周一休展）",
        "address": "创意园 B 栋 305 室",
        "contact_note": "如需商务合作、定制方案或预约专人讲解，请留下电话或微信。",
        "voice": DEFAULT_VOICE,
        "faq": [
            {"q": "需要提前预约参观吗？", "a": "日常展厅开放参观；如需负责人深度讲解或洽谈项目，建议提前预约。"},
            {"q": "是否承接定制项目？", "a": "支持定制评估，具体周期与报价需根据需求由负责人确认。"},
            {"q": "有电子版画册吗？", "a": "可以扫码添加负责人微信获取最新电子画册与案例集。"},
        ],
        "prompt_rules": "展厅接待保持专业克制，不随意承诺工期与定制价格；遇到潜在合作客户时积极登记留资并及时通知负责人。",
        "sample_catalog": [
            {
                "name": "展厅基础参观讲解",
                "aliases": "参观,讲解,导览",
                "category": "接待服务",
                "price": "免费",
                "stock_status": "在售",
                "highlights": "约 20 分钟展厅动线与代表作品介绍",
                "enabled": True,
            },
            {
                "name": "品牌视觉诊断咨询",
                "aliases": "诊断,咨询,方案评估",
                "category": "咨询服务",
                "price": "499元/次",
                "stock_status": "在售",
                "highlights": "60 分钟一对一梳理，会后提供要点建议清单",
                "enabled": True,
            },
            {
                "name": "企业定制方案洽谈",
                "aliases": "定制,商务合作,项目报价",
                "category": "定制服务",
                "price": "需负责人评估",
                "stock_status": "在售",
                "highlights": "需根据需求范围与交付周期单独报价",
                "enabled": True,
            },
            {
                "name": "年度限量设计画册",
                "aliases": "画册,作品集,图册",
                "category": "展厅周边",
                "price": "128元",
                "stock_status": "紧张",
                "highlights": "精装彩印，收录近年重点落地案例",
                "enabled": True,
            },
        ],
    },
    "study_clinic": {
        "id": "study_clinic",
        "label": "自习室诊所",
        "shop_name": "XX 安静自习空间 / 预约前台",
        "welcome_message": "您好，请放轻声音。我可以帮您了解座位套餐、预约须知或通知值班人员。",
        "status_label": "安静时段 / 轻声交流",
        "business_hours": "周一至周日 08:30 - 22:30",
        "address": "示例大厦 5 层 508 室",
        "contact_note": "如需改签预约、办理次卡或紧急求助，请点击联系值班老师或扫码留言。",
        "voice": DEFAULT_VOICE,
        "faq": [
            {"q": "第一次来怎么体验？", "a": "可先查询体验卡价格并登记需求，值班人员会协助安排可用座位或时段。"},
            {"q": "可以带水杯和轻食吗？", "a": "自习区仅允许带密封水杯，饮食请前往门外休息区，保持安静与卫生。"},
            {"q": "临时有事可以改期吗？", "a": "请在预约时间前扫码联系值班人员办理改期登记。"},
        ],
        "prompt_rules": "语气轻柔克制、简短高效，避免打扰周围用户；涉及健康诊断或治疗承诺必须明确拒绝并引导咨询专业人员。",
        "sample_catalog": [
            {
                "name": "单次体验卡（4小时）",
                "aliases": "体验卡,单次,临时卡",
                "category": "座位套餐",
                "price": "29元",
                "stock_status": "在售",
                "highlights": "含独立护眼灯、插座与安静区座位",
                "enabled": True,
            },
            {
                "name": "全日畅学卡",
                "aliases": "日卡,全日卡,一天",
                "category": "座位套餐",
                "price": "49元",
                "stock_status": "在售",
                "highlights": "当日营业时间内不限时使用，含茶水自助",
                "enabled": True,
            },
            {
                "name": "周卡（7天连续）",
                "aliases": "周卡,七天卡",
                "category": "周期卡",
                "price": "199元",
                "stock_status": "在售",
                "highlights": "适合备考冲刺阶段，可登记固定区域偏好",
                "enabled": True,
            },
            {
                "name": "储物柜月租",
                "aliases": "储物柜,寄物,柜子",
                "category": "配套服务",
                "price": "30元/月",
                "stock_status": "紧张",
                "highlights": "一柜一锁，方便存放书籍与资料",
                "enabled": True,
            },
        ],
    },
}

PRESET_ORDER = ("smart_home", "retail", "cafe", "studio", "study_clinic")


def list_presets() -> list[dict[str, Any]]:
    """返回全部 4 套行业预设的深拷贝列表。"""
    return [copy.deepcopy(PRESETS[pid]) for pid in PRESET_ORDER]


def get_preset(preset_id: str) -> dict[str, Any] | None:
    """按 ID 获取指定行业预设的深拷贝，不存在时返回 None。"""
    preset = PRESETS.get((preset_id or "").strip())
    return None if preset is None else copy.deepcopy(preset)


def apply_preset(
    storage: GreeterStorage,
    preset_id: str,
    replace_catalog: bool = False,
) -> dict[str, Any]:
    """将指定行业预设写入店铺设置，可选同时替换示例商品表。"""
    preset = get_preset(preset_id)
    if preset is None:
        raise ValueError(f"未知的行业预设: {preset_id}")

    settings_patch = {
        "preset_id": preset["id"],
        "shop_name": preset["shop_name"],
        "welcome_message": preset["welcome_message"],
        "status_label": preset["status_label"],
        "business_hours": preset["business_hours"],
        "address": preset["address"],
        "contact_note": preset["contact_note"],
        "voice": preset["voice"],
        "faq": preset["faq"],
        "prompt_rules": preset["prompt_rules"],
    }
    storage.update_settings(settings_patch)

    catalog_count = len(storage.list_catalog_items())
    if replace_catalog:
        replaced = storage.replace_catalog_items(preset["sample_catalog"])
        catalog_count = len(replaced)

    return {
        "preset_id": preset["id"],
        "label": preset["label"],
        "settings": settings_patch,
        "catalog_replaced": bool(replace_catalog),
        "catalog_count": catalog_count,
    }
