/* Simplified Chinese (zh-CN) interface.
 *
 * How it works
 * - The language is chosen in the head (inline script in index.html) from
 *   localStorage "garmin-lang", else the browser language, and written to
 *   <html lang>. app.js already reads that for the evidence-tile copy.
 * - English stays the source text everywhere. In zh-CN this file swaps the
 *   page's own text for Chinese: exact-match strings from ZH, then a few
 *   patterns for text built at runtime (sync age, greeting, statuses). Text
 *   with no entry stays English, so nothing ever disappears.
 * - A MutationObserver covers everything app.js renders later; a Chart.js
 *   plugin translates legend / axis / tooltip labels.
 * - Never translated: the user's own words and the AI's (chat, notes, meal
 *   names, inputs) and the detailed research tooltips (citations are kept in
 *   their original wording).
 * - Switching language reloads the page, like the theme button.
 *
 * Wording is machine-assisted; native-speaker review is welcome.
 */
(function () {
  'use strict';

  const LANG_KEY = 'garmin-lang';
  const isZh = document.documentElement.lang === 'zh-CN';

  // ---- exact-match catalogue (English source → Chinese) -------------------
  const ZH = {
    // Header & navigation
    'Garmin Health Insights': 'Garmin 健康洞察',
    'Dashboard': '仪表盘', 'Journal': '日志', 'Entities': '自定义图表',
    'User': '用户', 'Active user': '当前用户', 'Theme': '主题', 'Checking...': '检查中…',
    'Language': '语言', 'Synced just now': '刚刚已同步', 'Never synced': '从未同步',
    'Hello.': '你好。', 'Today': '今天', 'Today at a glance': '今日概览',
    // Date range & customise
    '7d': '7天', '14d': '14天', '30d': '30天', '90d': '90天', 'to': '至', 'Apply': '应用',
    '⚙ Customize': '⚙ 自定义', 'Show / hide cards & charts': '显示 / 隐藏卡片和图表',
    'Show / hide charts': '显示 / 隐藏图表', 'Show all': '全部显示', 'Hide all': '全部隐藏',
    'Expand all': '全部展开', 'Collapse all': '全部折叠', 'Close': '关闭',
    'Tip: click any chart heading (▾) to collapse just that one. Untick to hide it completely.':
      '提示：点击任一图表标题（▾）可单独折叠该图表；取消勾选则完全隐藏。',
    'Chart categories': '图表分类',
    // Chart categories (built in app.js)
    'Overview': '概览', 'Sleep': '睡眠', 'Recovery & Stress': '恢复与压力',
    'Activity & Training': '活动与训练', 'Fitness & Body': '体能与身体',
    'Lifestyle & Behaviors': '生活方式与行为', 'Environment': '环境',
    'Menstrual Cycle': '月经周期', 'More': '更多',
    // Today cards
    'Sleep Score': '睡眠评分', 'Resting HR': '静息心率', 'Overnight HRV': '夜间 HRV',
    'Body Battery (wake)': '身体电量（醒来时）', 'Steps (yesterday)': '步数（昨天）',
    'Stress %': '压力 %', 'Health Agent': '健康助手', 'Ask about any of this.': '可以就这些内容提问。',
    "Last night's sleep": '昨晚的睡眠', 'Anomalies this week': '本周异常', 'My baselines': '我的基线',
    'Alcohol vs sleep/HRV': '饮酒与睡眠/HRV', 'Active experiments': '进行中的实验',
    'Bedroom temp & sleep': '卧室温度与睡眠',
    // Chart & section headings
    '30-Day Trend': '30 天趋势', 'RHR': '静息心率', 'HRV': 'HRV', 'Battery': '电量', 'Steps': '步数',
    'Peak Time of Day': '一天中的高峰时段',
    'Hourly composite index from stress, Body Battery, energy check-ins & glucose stability':
      '由压力、身体电量、精力签到和血糖稳定性合成的每小时指数',
    'Sleep Architecture': '睡眠结构', 'Recovery Signals (normalized to 7-day baseline)': '恢复信号（相对 7 天基线）',
    'Activity Intensity (minutes/day)': '活动强度（分钟/天）', 'Stress vs Body Battery': '压力与身体电量',
    'Intraday Heatmap': '日内热力图', 'Stress': '压力', 'Body Battery': '身体电量', 'Heart Rate': '心率',
    'Training Load — Acute vs Chronic (ACWR)': '训练负荷 — 急性与慢性（ACWR）',
    'Training Readiness — Factor Breakdown': '训练准备度 — 因素分解',
    'Heat Acclimation': '热适应',
    'Percentage adapted to training in heat · builds with exposure, decays without it':
      '对高温训练的适应百分比 · 随暴露积累，缺少暴露时衰减',
    'Bedroom Temperature': '卧室温度', 'Sleep Window': '睡眠时段',
    'Sleep Timeline — Bedtime / Waketime': '睡眠时间线 — 入睡 / 起床',
    'Body Composition': '身体成分', 'Body Composition Detail': '身体成分详情',
    'Glucose (CGM)': '血糖（CGM）', 'Meal Responses': '餐后反应', 'Scale Detail': '体脂秤详情',
    'Segmental Muscle': '分段肌肉', 'Segmental Fat': '分段脂肪',
    'Behavior Impact (last 90 days)': '行为影响（最近 90 天）',
    'Anomaly Calendar (z-score vs 30d baseline)': '异常日历（相对 30 天基线的 z 分数）',
    'low / outside band': '偏低 / 超出范围', 'within ±1σ': '在 ±1σ 内', 'high / above band': '偏高 / 高于范围',
    'HR Zone Distribution': '心率区间分布', 'Metric Correlation Matrix': '指标相关矩阵',
    'Activity Map': '活动地图', 'Pick an activity to view its GPS route': '选择一项活动查看 GPS 路线',
    'Plain': '普通', 'Colour by heart rate': '按心率着色', 'Colour by elevation': '按海拔着色',
    'Copy stats': '复制数据', 'Copy all activity stats to clipboard': '将活动数据全部复制到剪贴板',
    'Phase, day-of-cycle and flow (last 90 days)': '阶段、周期天数和经量（最近 90 天）',
    'Environmental Context': '环境背景', 'Weather & Air Quality': '天气与空气质量',
    'Temperature, AQI and pollen for the selected window': '所选时段的温度、AQI 和花粉',
    'Air Quality (European AQI & PM2.5)': '空气质量（欧洲 AQI 和 PM2.5）',
    'Pollen (grains/m³)': '花粉（粒/m³）', 'Environment ↔ Recovery': '环境 ↔ 恢复',
    'Allergy Symptoms ↔ Pollen': '过敏症状 ↔ 花粉', 'Asthma Symptoms ↔ Air Quality': '哮喘症状 ↔ 空气质量',
    'Bedroom Temperature ↔ Sleep': '卧室温度 ↔ 睡眠',
    'Overnight Heart-Rate Fall': '夜间心率下降', 'Overnight Desaturation & Fragmentation': '夜间血氧下降与睡眠碎片化',
    'Migraine Root-Cause Scan': '偏头痛诱因排查', 'Lifestyle & Health Insights': '生活方式与健康洞察',
    'Research Signal Scorecard': '研究信号评分卡',
    'At-a-glance synthesis of research-aligned markers before chart deep dives': '深入图表前，先速览与研究对应的指标',
    'Pre-symptom Illness Radar': '症状前疾病雷达', 'Recovery Debt': '恢复负债', 'Inflammation Index': '炎症指数',
    'Sleep Regularity Index': '睡眠规律指数', 'Social Jet Lag': '社交时差', 'Stress Resilience Score': '压力韧性评分',
    'Body Battery Decay Slope': '身体电量衰减斜率', 'Behavior Recovery Cost': '行为恢复成本',
    'Behavior Dose-Response': '行为剂量反应', 'Caffeine Timing Comparison': '咖啡因时间对比',
    'Habit Half-Life': '习惯半衰期', 'Behavior Streak Calendar': '行为连续日历', 'Behavior Co-occurrence': '行为共现',
    'Stress Trigger Leaderboard': '压力诱因排行', 'Step-Count Survival Curve': '步数生存曲线',
    'WHO Activity Target': 'WHO 活动目标', 'Activity vs Current Evidence': '活动与现有证据对照',
    'Your recent data against the research behind each target': '将你的近期数据与各项目标背后的研究对照',
    'Stress Hour-of-Day Fingerprint': '压力的时段特征', 'VO2 Max / Fitness Age': '最大摄氧量 / 体能年龄',
    'Fitness Trajectory': '体能轨迹', 'Vitals by Menstrual Phase': '各月经阶段的生命体征',
    'Cycle-Day Curve (RHR & HRV)': '周期日曲线（静息心率和 HRV）', 'Cycle Calendar': '周期日历',
    'Menstrual': '月经期', 'Follicular': '卵泡期', 'Ovulatory': '排卵期', 'Luteal': '黄体期',
    'Sleep Architecture by Phase': '各阶段睡眠结构', 'Stress & Body Battery by Phase': '各阶段压力与身体电量',
    'Cycle Length — Year Over Year': '周期长度 — 逐年对比', 'Per-Cycle Vital Averages': '每个周期的体征均值',
    'Phase Duration per Cycle': '每个周期的阶段时长',
    // AI scan & prompts
    'AI Health Scan': 'AI 健康扫描', 'Date range (optional):': '日期范围（可选）：', 'Clear': '清除',
    'General Scan': '综合扫描', 'Morning Brief': '晨间简报', 'Midday Check-in': '午间检查',
    'Evening Review': '晚间回顾', 'Pre-bed Wind-down': '睡前放松', 'Weekly Summary': '每周总结',
    "Don't want to spend API tokens? Copy or download the prompt and paste/upload it into your own LLM chat (Claude.ai, ChatGPT, Gemini…):":
      '不想消耗 API 额度？复制或下载提示词，粘贴/上传到你自己的大模型聊天中（Claude.ai、ChatGPT、Gemini…）：',
    '📋 General': '📋 综合', '📋 Morning': '📋 晨间', '📋 Midday': '📋 午间', '📋 Evening': '📋 晚间',
    '📋 Night': '📋 睡前', '📋 Weekly': '📋 每周',
    // Entities
    'Custom Chart': '自定义图表',
    'Pick one or more metrics, choose a date range and chart type, then build. Every numeric field from your daily summary cache is available.':
      '选择一个或多个指标、日期范围和图表类型，然后生成。每日汇总中的所有数值字段都可使用。',
    'Metrics': '指标', 'Loading…': '加载中…', 'Days': '天数', 'Last 7 days': '最近 7 天', 'Last 14 days': '最近 14 天',
    'Last 30 days': '最近 30 天', 'Last 60 days': '最近 60 天', 'Last 90 days': '最近 90 天',
    'Chart type': '图表类型', 'Line': '折线图', 'Bar': '柱状图', 'Build chart': '生成图表', 'Clear selection': '清除选择',
    'No chart yet — pick at least one metric and click Build.': '还没有图表 — 至少选择一个指标并点击生成。',
    // Journal sub-tabs
    'Journal sections': '日志分区', '📝 Daily Note': '📝 每日笔记', '🍽️ Log food': '🍽️ 记录饮食',
    '🩸 Glucose': '🩸 血糖', '⚖️ Weigh-in': '⚖️ 称重',
    // Daily note
    'Daily Note': '每日笔记',
    'Write what you actually did that day — workouts, food, alcohol, travel, stress, illness, anything. The AI reads these alongside your metrics and weights them heavily when explaining the day.':
      '写下当天实际做了什么 — 运动、饮食、饮酒、出行、压力、生病，什么都可以。AI 会结合你的指标阅读这些内容，并在解释当天情况时重点参考。',
    'Date': '日期', 'Save note': '保存笔记', 'Clear note': '清除笔记',
    'e.g. Hard 10k run before work, two coffees, glass of wine with dinner, slept badly — noisy neighbours.':
      '例如：上班前高强度跑了 10 公里，两杯咖啡，晚餐喝了一杯葡萄酒，睡得不好 — 邻居太吵。',
    'day with a note · click any day to view or add': '有笔记的日子 · 点击任意一天查看或添加',
    'Recent notes': '最近的笔记', 'Previous month': '上个月', 'Next month': '下个月',
    'Note saved': '笔记已保存', 'Note cleared': '笔记已清除', 'Could not load note': '无法加载笔记',
    // Supplements
    'Supplements': '补剂', 'Edit': '编辑', 'Done': '完成', 'Morning': '早晨', 'Night': '晚上',
    'Save sets': '保存组合', 'Comma-separated. Remembered on this device.': '用逗号分隔。保存在此设备上。',
    'Log a single supplement': '记录单个补剂', 'Tap Edit to add': '点击编辑添加',
    'Sets saved': '组合已保存', 'Removed': '已移除', 'Could not remove': '无法移除',
    'Could not load supplements': '无法加载补剂记录',
    // Plant names (Food → Plants this week)
    'Tomato': '番茄', 'Sweet potato': '红薯', 'Garlic': '大蒜', 'Black pepper': '黑胡椒', 'Chilli': '辣椒（香料）', 'Fennel seed': '茴香籽',
    'Mustard seed': '芥菜籽', 'Pumpkin seed': '南瓜子', 'Sunflower seed': '葵花籽', 'Spring onion': '葱', 'Butternut squash': '奶油南瓜', 'Green beans': '四季豆',
    'Mangetout': '荷兰豆', 'Sweetcorn': '甜玉米', 'Popcorn': '爆米花', 'Red cabbage': '紫甘蓝', 'Brussels sprouts': '抱子甘蓝', 'Peanut': '花生',
    'Coconut': '椰子', 'Passion fruit': '百香果', 'Chickpeas': '鹰嘴豆', 'Lentils': '扁豆', 'Kidney beans': '芸豆', 'Black beans': '黑豆',
    'Haricot beans': '白芸豆', 'Butter beans': '利马豆', 'Cannellini beans': '白腰豆', 'Pinto beans': '斑豆', 'Borlotti beans': '博罗特豆', 'Broad beans': '蚕豆',
    'Soya': '大豆', 'Split peas': '干豌豆瓣', 'Mixed beans': '杂豆', 'Oats': '燕麦', 'Brown rice': '糙米', 'Wild rice': '野米',
    'Quinoa': '藜麦', 'Buckwheat': '荞麦', 'Barley': '大麦', 'Rye': '黑麦', 'Spelt': '斯佩尔特小麦', 'Bulgur': '布格麦',
    'Millet': '小米', 'Wholewheat': '全麦', 'Almond': '杏仁', 'Walnut': '核桃', 'Cashew': '腰果', 'Pistachio': '开心果',
    'Hazelnut': '榛子', 'Pecan': '碧根果', 'Brazil nut': '巴西坚果', 'Macadamia': '夏威夷果', 'Pine nuts': '松子', 'Chia': '奇亚籽',
    'Flaxseed': '亚麻籽', 'Sesame': '芝麻', 'Hemp seed': '火麻籽', 'Mixed nuts': '混合坚果', 'Apple': '苹果', 'Pear': '梨',
    'Banana': '香蕉', 'Orange': '橙子', 'Easy peeler': '柑橘', 'Lemon': '柠檬', 'Lime': '青柠', 'Grapefruit': '西柚',
    'Grapes': '葡萄', 'Strawberry': '草莓', 'Raspberry': '树莓', 'Blueberry': '蓝莓', 'Blackberry': '黑莓', 'Cranberry': '蔓越莓',
    'Cherry': '樱桃', 'Plum': '李子', 'Peach': '桃子', 'Apricot': '杏', 'Mango': '芒果', 'Pineapple': '菠萝',
    'Kiwi': '猕猴桃', 'Melon': '甜瓜', 'Pomegranate': '石榴', 'Fig': '无花果', 'Dates': '椰枣', 'Avocado': '牛油果',
    'Olive': '橄榄', 'Rhubarb': '大黄', 'Papaya': '木瓜', 'Lychee': '荔枝', 'Mixed berries': '混合浆果', 'Potato': '土豆',
    'Carrot': '胡萝卜', 'Onion': '洋葱', 'Leek': '韭葱', 'Broccoli': '西兰花', 'Cauliflower': '花椰菜', 'Cabbage': '卷心菜',
    'Kale': '羽衣甘蓝', 'Spinach': '菠菜', 'Lettuce': '生菜', 'Rocket': '芝麻菜', 'Watercress': '西洋菜', 'Salad leaves': '沙拉叶',
    'Cucumber': '黄瓜', 'Courgette': '西葫芦', 'Aubergine': '茄子', 'Pepper': '甜椒', 'Mushroom': '蘑菇', 'Peas': '豌豆',
    'Asparagus': '芦笋', 'Celery': '芹菜', 'Beetroot': '甜菜根', 'Parsnip': '欧防风', 'Swede': '芜菁甘蓝', 'Radish': '萝卜',
    'Pumpkin': '南瓜', 'Artichoke': '洋蓟', 'Fennel': '茴香', 'Pak choi': '小白菜', 'Okra': '秋葵', 'Seaweed': '海藻',
    'Bean sprouts': '豆芽', 'Basil': '罗勒', 'Oregano': '牛至', 'Thyme': '百里香', 'Rosemary': '迷迭香', 'Parsley': '欧芹',
    'Coriander': '香菜', 'Mint': '薄荷', 'Dill': '莳萝', 'Chives': '细香葱', 'Sage': '鼠尾草', 'Bay': '月桂叶',
    'Cumin': '孜然', 'Turmeric': '姜黄', 'Paprika': '红椒粉', 'Cinnamon': '肉桂', 'Ginger': '姜', 'Nutmeg': '肉豆蔻',
    'Cardamom': '豆蔻', 'Cloves': '丁香', 'Star anise': '八角', 'Saffron': '藏红花', 'Vanilla': '香草', 'Curry spices': '咖喱香料',
    'Mixed herbs': '混合香草',
    // My Day sub-tab
    '🌙 My Day': '🌙 我的一天', 'How was my day?': '今天过得怎么样？', 'Days to review': '待回顾的日子', '🍽️ Log what you ate': '🍽️ 记录你吃了什么', '🔢 Get stats': '🔢 获取营养数据', 'Logged before — tap to reuse its macros:': '以前记录过——点按即可复用其营养数据：', 'Type what you ate first.': '请先输入你吃了什么。', 'Working out the macros from your description…': '正在根据你的描述计算营养数据……', 'What your answers show': '你的回答说明了什么', 'Answer a few moments and your repeat causes show up here.': '回答几个时刻后，重复出现的原因会显示在这里。', 'Not enough answers yet to call anything a pattern.': '回答还不够多，暂时看不出规律。', 'questions waiting': '有待回答的问题',
    'all answered': '已全部回答', '✓ Saved': '✓ 已保存', '✓ All answered': '✓ 已全部回答', 'Nothing unexplained — no questions for this day.': '没有无法解释的情况 — 这一天没有问题。',
    'A quiet day — nothing stood out in the data.': '平静的一天 — 数据中没有突出的情况。', 'Nothing to show for this day.': '这一天没有可显示的内容。', 'Every day this month is answered.': '本月每天都已回答。', 'Add a detail (optional)': '补充细节（可选）',
    'Your note': '你的备注', 'What was going on?': '当时发生了什么？', 'What was happening?': '当时在做什么？', 'Did you eat or drink something?': '你吃了或喝了什么吗？',
    'How did you feel?': '你感觉怎么样？', 'What were you doing?': '你在做什么？', 'Work': '工作', 'Family': '家庭',
    'Commute / driving': '通勤 / 开车', 'Caffeine': '咖啡因', 'Social': '社交', 'Worry': '担忧',
    'Not sure': '不确定', 'Stress or anxiety': '压力或焦虑', 'Hot shower / bath': '热水淋浴 / 泡澡', 'Unrecorded exercise': '未记录的运动',
    'Feeling ill': '身体不适', 'Ate something': '吃了东西', 'Sugary drink': '含糖饮料', 'Exercise': '运动',
    'Felt fine': '感觉还好', 'Shaky / hungry': '发抖 / 饥饿', 'Tired / foggy': '疲倦 / 昏沉', 'Lying on the sensor': '压到了传感器',
    'Walk': '散步', 'Housework': '家务', 'Shopping': '购物', 'With the kids': '陪孩子',
    'Other': '其他', 'A steady day': '平稳的一天', 'A steady day so far': '目前为止平稳的一天',
    'What woke you?': '是什么把你吵醒的？', 'What might explain it?': '可能是什么原因？', 'How are you feeling?': '你感觉怎么样？',
    'Kids': '孩子', 'Toilet': '上厕所', 'Too hot / cold': '太热 / 太冷', 'Noise': '噪音', 'Mind racing': '思绪纷乱',
    'Alcohol': '饮酒', 'Late / heavy meal': '晚餐太晚 / 太多', 'Stress / worry': '压力 / 担忧', 'Too warm': '太热',
    'Late workout': '睡前运动', 'Fine': '还好', 'Run down': '疲惫', 'Getting ill': '快生病了', 'Hungover': '宿醉',
    'Sore from training': '训练后酸痛', 'Restless night': '睡得不安稳', 'Body under strain': '身体处于疲劳状态',
    'Awake in the night': '夜间醒来', 'Morning strain': '早晨疲劳',
    // Food sub-tab
    '🥗 Food': '🥗 饮食', 'Food': '饮食', 'Plants this week': '本周植物种类',
    'Protein': '蛋白质', 'Fibre': '膳食纤维', 'Carbs': '碳水', 'Fat': '脂肪', 'Sugars': '糖',
    'Vegetables': '蔬菜', 'Fruit': '水果', 'Wholegrains': '全谷物', 'Beans & pulses': '豆类',
    'Nuts & seeds': '坚果和种子', 'Herbs & spices': '香草和香料', 'This week': '本周',
    'Plant points': '植物分', 'Previous day': '前一天', 'Next day': '后一天',
    '✓ reached': '✓ 已达到', '✓ on target': '✓ 已达标', '✓ goal reached': '✓ 已达成目标',
    "No plants found in this week's meals yet.": '本周的餐食中尚未发现植物。',
    'No meals logged for this day yet — tap ＋ Log food.':
      '这一天还没有记录餐食 — 点击 ＋ 记录饮食。',
    'Calorie target: UK average requirement (no Garmin Connect nutrition goal found).':
      '热量目标：英国平均需求（未找到 Garmin Connect 营养目标）。',
    'Already logged — tap ✕ on a chip to undo': '已记录 — 点击标签上的 ✕ 可撤销',
    // Meals & check-ins
    'Log check-in': '记录签到', 'Log a Meal': '记录一餐', 'When': '时间', 'What': '吃了什么',
    '📷 Camera': '📷 拍照', '🖼️ Gallery (1–5)': '🖼️ 相册（1–5 张）', 'Macros & Tags': '营养素和标签', '▥ Barcode': '▥ 条形码', '＋ Log food': '＋ 记录饮食',
    'Portions': '份数', 'Now': '现在', '15 min ago': '15 分钟前', '30 min ago': '30 分钟前', '1 h ago': '1 小时前', '2 h ago': '2 小时前',
    'Fewer portions': '减少份数', 'More portions': '增加份数', 'Quick times': '快捷时间', 'Grams eaten': '食用克数',
    'The dashboard has been updated.': '面板已更新。', 'Reload': '刷新', 'Undo': '撤销', 'Try again': '重试',
    'Carbs (g)': '碳水（克）', 'Sugar (g)': '糖（克）', 'Protein (g)': '蛋白质（克）', 'Fat (g)': '脂肪（克）',
    'Fibre (g)': '膳食纤维（克）', 'kcal': '千卡', 'Tags': '标签', 'Look up': '查询', 'Scan barcode': '扫描条形码',
    'Barcode': '条形码', 'grams': '克', 'Save meal': '保存这一餐', 'Cancel edit': '取消编辑',
    'Quick re-log:': '快速重复记录：', '1-tap save': '一键保存',
    'This sitting': '这一餐', 'Save sitting': '保存这一餐', '＋ Add to sitting': '＋ 加入这一餐',
    'Usually with:': '通常搭配：', 'When you usually eat': '你通常的用餐时间', 'Fewer': '收起',
    'e.g. Skyr, kefir & granola — typing a quick hint before Camera/Gallery improves photo estimates':
      '例如：冰岛酸奶、开菲尔和格兰诺拉 — 拍照/选图前先输入简短提示，可提高照片估算准确度',
    'e.g. wholegrain, fruit': '例如：全谷物、水果',
    'Energy & Focus Check-in': '精力与专注签到', 'Note (optional)': '备注（可选）',
    'e.g. Post-lunch dip, sharp focus after walk': '例如：午饭后犯困，散步后专注力很好',
    'Energy': '精力', 'Focus': '专注', 'Hunger': '饥饿感', 'Mood': '心情', 'Save check-in': '保存签到',
    'no sensor data': '无传感器数据', 'Delete': '删除',
    // Glucose
    'Live CGM Status': '实时 CGM 状态', 'View Glucose Chart →': '查看血糖图表 →',
    'No recent CGM readings in this window.': '此时段内没有最近的 CGM 读数。',
    'Last 24 hours · ▼ meals · shaded band = tight range': '最近 24 小时 · ▼ 用餐 · 阴影带 = 目标范围',
    'Import Glucose (LibreView CSV)': '导入血糖（LibreView CSV）', 'Import CSV': '导入 CSV',
    'Latest': '最新', 'Last reading': '最近读数', 'Readings': '读数', 'Status': '状态',
    '24h warm-up': '24 小时预热', 'In range': '在范围内', 'Sensors': '传感器', 'Excluded': '已排除',
    'Mean': '平均', 'Variability (CV)': '波动（CV）',
    '14-Day Sensor Planner': '14 天传感器计划',
    // Weigh-in
    'Log a Weigh-in': '记录称重', 'Height (cm)': '身高（厘米）', 'Age': '年龄', 'Sex': '性别',
    'Male': '男', 'Female': '女', '📶 Scan scale': '📶 扫描体脂秤', 'Scan scale': '扫描体脂秤',
    'Debug capture': '调试抓包', 'Upload to Garmin': '上传到 Garmin', 'Copy raw log': '复制原始日志',
    'Scan results': '扫描结果', 'Per limb': '各肢体', 'local only': '仅本地', 'local': '本地', 'Impedance': '阻抗',
    'Weight (kg) *': '体重（千克）*', 'BMI': 'BMI', 'Body fat (%)': '体脂率（%）', 'Body water (%)': '体水分（%）',
    'Muscle mass (kg)': '肌肉量（千克）', 'Bone mass (kg)': '骨量（千克）', 'Visceral fat': '内脏脂肪',
    'Metabolic age': '代谢年龄', 'BMR (kcal)': '基础代谢（千卡）', 'Physique rating': '体型评级',
    '⏰ For a trend you can trust, scan first thing in the morning — after the loo, before eating or drinking. Later in the day, food and fluid can move body fat by 1–2 points on the scale, so treat this reading as approximate.':
      '⏰ 想要可靠的趋势，请在早上起床如厕后、进食饮水前测量。白天的饮食和水分会让体脂读数波动 1–2 个百分点，因此这次读数仅供参考。',
    // Chat
    'Ask the Health Agent': '询问健康助手', 'Open the Health Agent chat': '打开健康助手聊天',
    'Health Agent chat': '健康助手聊天', 'Collapse chat': '收起聊天', 'Collapse welcome': '收起欢迎语',
    'Suggested questions': '推荐问题', 'Load recent chat memory': '加载最近的聊天记忆',
    'Clear conversation': '清空对话', 'Ask about your health data...': '询问你的健康数据…', 'Send': '发送',
    "Hello! I'm your personal health insights agent. I can analyse your Garmin data — ask me about your sleep, heart rate, HRV, activity history, lifestyle patterns, and more.":
      '你好！我是你的个人健康洞察助手。我可以分析你的 Garmin 数据 — 关于睡眠、心率、HRV、活动记录、生活习惯等都可以问我。',
    'Pick a suggestion below, or type your own question.': '选择下面的建议，或输入你自己的问题。',
    'Download prompt as a .txt file to upload into another LLM (contains your personal health data — share only with an LLM you trust)':
      '将提示词下载为 .txt 文件以上传到其他大模型（包含你的个人健康数据 — 只分享给你信任的大模型）',
    'Copy prompt to paste into another LLM (no API tokens used; contains your personal health data — share only with an LLM you trust)':
      '复制提示词粘贴到其他大模型（不消耗 API 额度；包含你的个人健康数据 — 只分享给你信任的大模型）',
    // Chart dataset labels (Chart.js)
    'Sleep score': '睡眠评分', 'RHR (bpm)': '静息心率（次/分）', 'HRV (ms)': 'HRV（毫秒）',
    'Overnight HRV (ms)': '夜间 HRV（毫秒）', 'Low': '低', 'Moderate': '中等', 'High': '高', 'Very High': '很高',
    'Medium': '中', 'REM': '快速眼动', 'Light': '浅睡', 'Deep': '深睡', 'Awake': '清醒', 'Deep sleep': '深睡',
    'Weight (kg)': '体重（千克）', 'Muscle mass': '肌肉量', 'Body water %': '体水分 %', 'Fat mass (kg)': '脂肪量（千克）',
    'Fat-free mass (kg)': '去脂体重（千克）', 'Visceral fat (rating)': '内脏脂肪（评级）',
    'Body fat % (each scan)': '体脂率 %（每次测量）', 'Body fat % trend (median of last 3)': '体脂率 % 趋势（最近 3 次中位数）',
    'Weekday': '工作日', 'Weekend': '周末', 'Bedtime': '入睡', 'Waketime': '起床', 'Heart rate': '心率',
    'Elevation': '海拔', 'Predicted': '预测', 'Composite': '综合', 'Peak-Time Index': '高峰时段指数',
    'Meals': '用餐', 'Excluded (early sensor / compression)': '已排除（传感器早期 / 压迫）',
    'Respiration (br/min)': '呼吸（次/分）', 'Heat acclimation (%)': '热适应（%）', 'Altitude acclimation (%)': '高原适应（%）',
    'Vigorous': '高强度', 'Vigorous (×2)': '高强度（×2）',
    'Z1 warm-up': 'Z1 热身', 'Z2 easy': 'Z2 轻松', 'Z3 aerobic': 'Z3 有氧', 'Z4 threshold': 'Z4 乳酸阈', 'Z5 max': 'Z5 极限',
    'Chronic load (28d)': '慢性负荷（28 天）', 'Cumulative debt': '累计负债', 'Day of cycle': '周期第几天',
    'Cycle length (days)': '周期长度（天）', 'Flow intensity': '经量', 'Recovery': '恢复', 'Resilience': '韧性',
    'Max °C': '最高 °C', 'Min °C': '最低 °C', 'Precip (mm)': '降水（毫米）', 'European AQI': '欧洲 AQI',
    'Nights': '夜数', 'Score': '分数', 'Idea': '想法',
    // Today cards: chips, sleep breakdown, calendar weekdays
    'good': '良好', 'fair': '一般', 'high': '偏高', 'low': '偏低',
    'Sleep score, last 14 nights': '睡眠评分，最近 14 晚',
    'Mo': '一', 'Tu': '二', 'We': '三', 'Th': '四', 'Fr': '五', 'Sa': '六', 'Su': '日',
    // Today summary sentence — app.js builds it from fixed phrases around <b> numbers
    'Last night you slept': '昨晚你睡了', 'for a sleep score of': '，睡眠评分为',
    'about usual': '与平时相当', 'better than usual': '好于平时', 'lower than usual': '低于平时',
    'your 7-day average.': '（与 7 天平均相比）。', 'Your latest sleep score is': '你最近的睡眠评分为',
  };

  // ---- patterns for text built at runtime ---------------------------------
  const UNIT = { s: '秒', m: '分钟', h: '小时', d: '天' };
  const zhDur = d => d.replace(/(\d+) h (\d+) min/, '$1 小时 $2 分钟').replace(/(\d+) min/, '$1 分钟');
  const PATTERNS = [
    [/^Synced (\d+)([mhd]) ago$/, (_, n, u) => `${n}${UNIT[u]}前已同步`],
    [/^Good (morning|afternoon|evening)(?:, (.+))?\.$/,
      (_, part, name) => `${{ morning: '早上好', afternoon: '下午好', evening: '晚上好' }[part]}${name ? `，${name}` : ''}。`],
    [/^\d[\d.,]* (?:kcal|g (?:protein|fibre|carbs))(?: · \d[\d.,]* (?:kcal|g (?:protein|fibre|carbs)))*$/,
      m => m.replace(/g protein/g, 'g 蛋白质').replace(/g fibre/g, 'g 纤维').replace(/g carbs/g, 'g 碳水')],
    [/^Stress (\d+) for (.+)$/, (_, v, d) => `压力 ${v}，持续 ${zhDur(d)}`],
    [/^Heart rate (\d+) bpm while still$/, (_, v) => `静止时心率 ${v} bpm`],
    [/^Glucose ([\d.]+) → ([\d.]+)$/, (_, a, b) => `血糖 ${a} → ${b}`],
    [/^Glucose down to ([\d.]+)$/, (_, v) => `血糖降至 ${v}`],
    [/^On your feet for (.+)$/, (_, d) => `走动了 ${zhDur(d)}`],
    [/^Awake for (.+)$/, (_, d) => `醒了 ${zhDur(d)}`],
    [/^(\d+) of (\d+) answered$/, (_, a, b) => `已回答 ${a} / ${b}`],
    [/^(\d+) to answer$/, (_, n) => `${n} 个待回答`],
    [/^\+ (\d+) more days with questions — pick them on the calendar\.$/, (_, n) => `还有 ${n} 天有问题 — 请在日历中选择。`],
    [/^(?:(?:[Bb]usy|[Aa]ctive|[Ss]teady) (?:morning|afternoon|evening|all day)(?: and (?:afternoon|evening))*(?:, |$))+$/,
      m => m.toLowerCase().replace(/busy|active|steady|all day|morning|afternoon|evening| and |, /g, w => (
        { busy: '忙碌的', active: '活跃的', steady: '平稳的', 'all day': '一整天', morning: '上午', afternoon: '下午',
          evening: '晚上', ' and ': '和', ', ': '，' }[w])).replace(/\s+/g, '')],
    [/^Body Battery (\d+) → (\d+)( so far)?\.$/, (_, a, b, f) => `身体电量 ${a} → ${b}${f ? '（截至目前）' : ''}。`],
    [/^Stress peaked at (\d+) around (\d\d:\d\d)(?: \(you said: (.+)\))?\.$/,
      (_, v, t, said) => `压力在 ${t} 左右达到峰值 ${v}${said ? `（你说：${ZH[said] || said}）` : ''}。`],
    [/^Glucose ([\d.]+)–([\d.]+) mmol\/L, (\d+)% in range(?:, (\d+) lows?)?\.$/,
      (_, a, b, p, n) => `血糖 ${a}–${b} mmol/L，${p}% 在范围内${n ? `，${n} 次偏低` : ''}。`],
    [/^([\d,]+) steps\.$/, (_, n) => `${n} 步。`],
    [/^([\d.,]+(?: g)?) to go$/, (_, v) => `还差 ${v}`],
    [/^([\d.,]+(?: g)?) left$/, (_, v) => `剩余 ${v}`],
    [/^([\d.,]+(?: g)?) over$/, (_, v) => `超出 ${v}`],
    [/^\/ ([\d.,]+) points$/, (_, v) => `/ ${v} 分`],
    [/^(\d+) plants? · ✓ goal reached$/, (_, n) => `${n} 种植物 · ✓ 已达成目标`],
    [/^(\d+) plants? · ([\d.]+) to go$/, (_, n, v) => `${n} 种植物 · 还差 ${v}`],
    [/^Goal \((\d+)\)$/, (_, n) => `目标（${n}）`],
    [/^Totals may read low: (.+)\.$/, (_, w) => `总量可能偏低：${w.replace(/(\d+) without (\w+)/g, '$1 餐缺少$2')}。`],
    [/^Calorie target from your Garmin Connect nutrition goal \(([\d,]+) kcal(?:, ([\d,]+) with today's activity)?\)\.$/,
      (_, a, b) => `热量目标来自你的 Garmin Connect 营养目标（${a} kcal${b ? `，含今日活动为 ${b}` : ''}）。`],
    [/^Logged (\d+) supplements$/, (_, n) => `已记录 ${n} 种补剂`],
    [/^✓ Logged (\d\d:\d\d)$/, (_, t) => `✓ 已记录 ${t}`],
    [/^Logged (.+)$/, (_, what) => `已记录 ${what}`],
    [/^Could not log: (.+)$/, (_, why) => `无法记录：${why}`],
    [/^No check-ins logged on (\S+)\.$/, (_, d) => `${d} 没有签到记录。`],
    [/^Glucose \((.+)\)$/, (_, u) => `血糖（${u}）`],
    [/^Tight range (.+)$/, (_, r) => `目标范围 ${r}`],
    [/^In ([\d.]+)–([\d.]+)$/, (_, a, b) => `在 ${a}–${b} 内`],
    [/^(\d) \/ 5$/, (_, n) => `${n} / 5`],
    [/^([+−-][\d.,]+) vs 7d avg$/, (_, d) => `较 7 天均值 ${d}`],
    [/^(\d+)h (\d+)m asleep$/, (_, h, m) => `睡眠 ${h}小时${m}分`],
    [/^(Deep|REM|Light|Awake) (\d+)h (\d+)m$/,
      (_, st, h, m) => `${{ Deep: '深睡', REM: '快速眼动', Light: '浅睡', Awake: '清醒' }[st]} ${h}小时${m}分`],
    [/^(\d+) to (\d+)$/, (_, a, b) => `${a} 至 ${b}`],
    [/^(January|February|March|April|May|June|July|August|September|October|November|December) (\d{4})$/,
      (_, mon, y) => `${y}年${['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
        'September', 'October', 'November', 'December'].indexOf(mon) + 1}月`],
    [/^([\d.]+) hours$/, (_, h) => `${h} 小时`],
    [/^On the night to (.+) you slept$/, (_, d) => `${d} 前一晚你睡了`],
    [/^\. (Overnight HRV|Yesterday's steps) (is|came in)$/,
      (_, w) => (w === 'Overnight HRV' ? '。夜间 HRV' : '。昨天的步数')],
    [/^(Overnight HRV is|Yesterday's steps came in)$/, (_, w) => (w.startsWith('Overnight') ? '夜间 HRV' : '昨天的步数')],
    [/^at (\d+) ms, and yesterday's steps came in$/, (_, n) => `，为 ${n} 毫秒；昨天的步数`],
    [/^at (\d+) ms\.$/, (_, n) => `，为 ${n} 毫秒。`],
    [/^([\d,]+) (over|under)$/, (_, n, d) => `${d === 'over' ? '多' : '少'} ${n} 步`],
  ];

  function tr(text) {
    if (!isZh || typeof text !== 'string') return text;
    const key = text.replace(/\s+/g, ' ').trim();
    if (!key) return text;
    // Keep the node's surrounding whitespace so inline spacing is unchanged.
    const lead = text.match(/^\s*/)[0];
    const trail = text.match(/\s*$/)[0];
    if (Object.prototype.hasOwnProperty.call(ZH, key)) return lead + ZH[key] + trail;
    for (const [re, fn] of PATTERNS) {
      const m = key.match(re);
      if (m) return lead + fn(...m) + trail;
    }
    return text;
  }

  // Never touch the user's or the AI's own words, or the research tooltips.
  const SKIP = 'script, style, textarea, input, code, pre, #chat-messages, .info-tooltip, ' +
    '.journal-list, .journal-item-text, .meal-name, .meal-list .meal-item > span:not(.resp-chip), ' +
    '#journal-text, #user-select, .user-badge, .food-meal-desc';
  const ATTRS = ['placeholder', 'title', 'aria-label'];

  function translateNode(root) {
    if (!root) return;
    if (root.nodeType === Node.TEXT_NODE) {
      const el = root.parentElement;
      if (el && !el.closest(SKIP)) {
        const out = tr(root.nodeValue);
        if (out !== root.nodeValue) root.nodeValue = out;
      }
      return;
    }
    if (root.nodeType !== Node.ELEMENT_NODE || root.closest(SKIP)) return;
    for (const el of [root, ...root.querySelectorAll('[placeholder],[title],[aria-label]')]) {
      if (el.closest(SKIP) && el.tagName !== 'TEXTAREA' && el.tagName !== 'INPUT') continue;
      for (const a of ATTRS) {
        const v = el.getAttribute(a);
        if (v) { const out = tr(v); if (out !== v) el.setAttribute(a, out); }
      }
    }
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: n => (n.parentElement && n.parentElement.closest(SKIP)
        ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const n of nodes) {
      const out = tr(n.nodeValue);
      if (out !== n.nodeValue) n.nodeValue = out;
    }
  }

  // ---- Dates: app.js formats with the browser's locale (undefined); in the
  // Chinese UI use zh-CN so headers, card dates and the calendar match. -------
  if (isZh) {
    for (const fn of ['toLocaleDateString', 'toLocaleString', 'toLocaleTimeString']) {
      const orig = Date.prototype[fn];
      Date.prototype[fn] = function (locales, options) {
        return orig.call(this, locales === undefined ? 'zh-CN' : locales, options);
      };
    }
  }

  // ---- Chart.js: legends, axis titles and tooltips ------------------------
  if (isZh && window.Chart && typeof window.Chart.register === 'function') {
    window.Chart.register({
      id: 'zhLabels',
      beforeUpdate(chart) {
        for (const ds of chart.data.datasets || []) {
          if (typeof ds.label === 'string' && !ds.label.startsWith('_')) ds.label = tr(ds.label);
        }
        const scales = chart.options && chart.options.scales;
        for (const key of Object.keys(scales || {})) {
          const t = scales[key] && scales[key].title;
          if (t && typeof t.text === 'string') t.text = tr(t.text);
        }
      },
    });
  }

  // ---- language toggle (header button next to the theme button) -----------
  function initToggle() {
    const btn = document.getElementById('lang-btn');
    if (!btn) return;
    btn.textContent = isZh ? 'EN' : '中';
    btn.title = isZh ? 'Switch to English' : '切换到中文';
    btn.setAttribute('aria-label', isZh ? 'Switch to English' : '切换到中文');
    btn.addEventListener('click', () => {
      try { localStorage.setItem(LANG_KEY, isZh ? 'en' : 'zh-CN'); } catch (e) { /* private mode */ }
      location.reload();
    });
  }

  function start() {
    initToggle();
    if (!isZh) return;
    translateNode(document.body);
    document.title = tr(document.title);
    new MutationObserver(muts => {
      for (const m of muts) {
        if (m.type === 'characterData') translateNode(m.target);
        else if (m.type === 'attributes') translateNode(m.target);
        else m.addedNodes.forEach(translateNode);
      }
    }).observe(document.body, {
      childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ATTRS,
    });
  }

  window.i18n = { tr, isZh };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
