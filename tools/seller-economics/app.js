(function () {
  'use strict';

  const econ = globalThis.PeerComputeSellerEconomics;
  if (!econ) {
    throw new Error('PeerComputeSellerEconomics engine failed to load.');
  }

  const I18N = {
    en: {
      docTitle: 'PeerCompute · Seller Economics Simulator',
      pageTitle: 'PeerCompute Seller Economics',
      pageSubtitle: 'Standalone offline simulator for mock USDC revenue, 1% marketplace fee vs free direct route, busy/idle power cost, net profit, and break-even price.',
      simBadge: 'Offline Local Simulation · Fictional Data Only',
      controlsHeading: 'Scenario Inputs',
      resetBtn: 'Reset',
      presetLabel: 'Fictional Presets',
      presets: {
        balanced: 'Balanced',
        zero_load: 'Zero Load',
        micro_order: 'Micro Order',
        high_power_loss: 'Loss Case',
        direct_free: 'Direct Free'
      },
      channelLabel: 'Settlement Route',
      channelMarketplace: 'Marketplace (1%/trade)',
      channelDirect: 'Direct (0% fee)',
      feeRoundingLabel: 'Per-Trade 1% Fee Rounding',
      roundingCeil: 'Round Up (ceil)',
      roundingFloor: 'Round Down (floor)',
      feeRoundingHintCeil: 'Conservative default: charges ceil(price / 100) µUSDC on each marketplace trade.',
      feeRoundingHintFloor: 'Alternative lower-bound mode: charges floor(price / 100) µUSDC per marketplace trade.',
      pricingSectionTitle: 'Pricing & Volume',
      lblPriceUsdc: 'Price per request (mock USDC)',
      lblRequestsPerDay: 'Requests per day',
      lblDays: 'Period length (days)',
      powerSectionTitle: 'Power & Electricity',
      lblOnlineHours: 'Online hours / day',
      lblBusyHours: 'Busy hours / day',
      lblIdleHoursDerived: 'Derived idle hours / day',
      lblBusyWatts: 'Busy power (W)',
      lblIdleWatts: 'Idle power (W)',
      lblElectricityRate: 'Electricity rate (USD / kWh)',
      kpiProfitLabel: 'Net Profit / Loss',
      kpiGrossLabel: 'Simulated Gross Revenue',
      kpiFeeLabel: 'Maintenance Fee Cost',
      kpiBreakEvenLabel: 'Break-Even Price / Req',
      statusBadges: {
        profit: 'Profit',
        loss: 'Loss',
        breakeven: 'Break-Even',
        'zero-load-loss': 'Zero Load · Loss',
        'zero-load-neutral': 'Zero Load · Neutral',
        invalid: 'Invalid Input'
      },
      breakdownHeading: 'Revenue & Cost Breakdown',
      routeMarketplaceTag: 'Marketplace (1%/trade)',
      routeDirectTag: 'Direct (0% fee)',
      legFeeLabel: 'Fee',
      legBusyLabel: 'Busy Power',
      legIdleLabel: 'Idle Power',
      legNetProfit: 'Net Profit',
      legNetLoss: 'Net Loss',
      legNetZero: 'Net Zero',
      powerHeading: 'Busy & Idle Power / Electricity',
      statBusyEnergyLabel: 'Busy Energy',
      statIdleEnergyLabel: 'Idle Energy',
      statTotalEnergyLabel: 'Total Energy',
      statElecPerReqLabel: 'Electricity / Request',
      compareHeading: 'Marketplace vs Direct Comparison',
      thMetric: 'Metric',
      thMarketplace: 'Marketplace (1%)',
      thDirect: 'Direct (0%)',
      thDelta: 'Direct Advantage',
      rowGross: 'Gross Revenue',
      rowFeePerTrade: 'Fee / Trade',
      rowTotalFee: 'Total Fee',
      rowEffectiveFee: 'Effective Fee %',
      rowElectricity: 'Total Electricity',
      rowNetProfit: 'Net Profit / Loss',
      rowBreakEven: 'Break-Even Price / Req',
      boundsHeading: 'Units, Assumptions, Rounding & Estimation Boundaries',
      bUnitsTitle: 'Units',
      bUnitsBody: '1 mock USDC = 1,000,000 µUSDC (6 decimals, matching ERC-20 USDC and PeerCompute config/provider.simulated.toml). Power is in watts (W), energy in kWh (exact integer cWh = 10⁻⁵ kWh internally), and time in hours to 0.01 h precision.',
      bAssumptionsTitle: 'Key Assumptions',
      bAssumptionsBody: 'Assumes 1 USD = 1 mock USDC for electricity conversion, uniform per-request price, 100% confirmed settlement (no rejections or timeouts), and constant wall-socket wattage during busy and idle hours.',
      bRoundingTitle: 'Integer Rounding Rules',
      bRoundingBody: 'All calculations use exact JavaScript BigInt integer arithmetic (zero floating-point math). Marketplace 1% fee is applied per trade (ceil default or floor) before multiplying by request count. Busy and idle electricity costs each round up (ceil) to 1 µUSDC so totals never understate cost. Break-even price is the exact minimum integer µUSDC where net profit ≥ 0.',
      bExcludedTitle: 'Not Modeled (Boundaries)',
      bExcludedBody: 'Excludes hardware depreciation, cooling/HVAC overhead, internet/relay bandwidth, blockchain gas or L2 bridge fees, taxes, FX slippage, downtime penalties, buyer rejections (50/50 split), refunds, dynamic pricing, and real demand. Fictional local simulation only — no yield promise.',
      footerText: 'PeerCompute local simulation tool · Fictional data only · No wallet, no real assets, no yield guarantee.',
      errorBannerTitle: 'Fix the invalid fields below to recompute:',
      warningBannerTitle: 'Notes:',
      errors: {
        required: 'Required value.',
        negative: 'Negative values are not allowed.',
        invalid_format: 'Enter a plain decimal number without scientific notation or symbols.',
        integer_only: 'Enter a whole integer.',
        too_many_decimals: 'Too many decimal places for this field.',
        out_of_range: 'Value is outside the allowed range.',
        busy_exceeds_online: 'Busy hours cannot exceed online hours.',
        invalid_option: 'Invalid option selected.'
      },
      warnings: {
        zero_requests_with_busy_hours: 'Requests/day is 0, yet busy hours/day > 0: busy wattage is still charged in this estimate.',
        idle_watts_exceeds_busy_watts: 'Idle power (W) exceeds busy power (W). Double-check your fictional inputs.',
        micro_order_fee_amplification: 'Micro-order fee amplification: under per-trade ceil rounding, prices below 0.000100 USDC incur at least 0.000001 USDC fee per trade (>1% effective fee).'
      },
      daysUnit: (d) => `${d} day${d === '1' ? '' : 's'}`,
      perDayAvg: (v) => `Daily avg: ${v} USDC`,
      microUnits: (v) => `${v} µUSDC`,
      feeSub: (perTrade, effPct) => `${perTrade} µUSDC/trade · ${effPct} eff.`,
      beMarginAbove: (gap) => `+${gap} USDC cushion above break-even`,
      beMarginBelow: (gap) => `${gap} USDC below break-even`,
      beMarginExact: 'At exact break-even price',
      beUnavailable: 'No requests (undefined)',
      totalReqsText: (n) => `${n} total requests`,
      kwhText: (v) => `${v} kWh`,
      hoursText: (v) => `${v} h`,
      usdcText: (v) => `${v} USDC`,
      sameValue: '0.000000'
    },
    zh: {
      docTitle: 'PeerCompute · 卖家收益测算模拟器',
      pageTitle: 'PeerCompute 卖家收益测算工具',
      pageSubtitle: '离线本地模拟工具：展示模拟 USDC 收入、市场逐笔 1% 维护费与直连免费对比、忙闲功耗与电费、净收益及保本价。',
      simBadge: '离线本地模拟 · 仅虚构数据',
      controlsHeading: '场景参数',
      resetBtn: '重置',
      presetLabel: '虚构预设',
      presets: {
        balanced: '均衡盈利',
        zero_load: '零负载',
        micro_order: '极小额订单',
        high_power_loss: '高耗亏损',
        direct_free: '直连免费'
      },
      channelLabel: '结算路径',
      channelMarketplace: '市场路径 (逐笔 1%)',
      channelDirect: '直连路径 (0% 费率)',
      feeRoundingLabel: '市场逐笔 1% 维护费舍入',
      roundingCeil: '向上取整 (ceil)',
      roundingFloor: '向下取整 (floor)',
      feeRoundingHintCeil: '保守默认：每笔市场交易按 ceil(单价 / 100) µUSDC 收取维护费。',
      feeRoundingHintFloor: '下界对比：每笔市场交易按 floor(单价 / 100) µUSDC 收取维护费。',
      pricingSectionTitle: '定价与请求量',
      lblPriceUsdc: '单次请求报价 (模拟 USDC)',
      lblRequestsPerDay: '每日请求数',
      lblDays: '测算周期 (天)',
      powerSectionTitle: '功耗与电价',
      lblOnlineHours: '每日在线时长 (小时)',
      lblBusyHours: '每日忙碌时长 (小时)',
      lblIdleHoursDerived: '推导闲置时长 / 天',
      lblBusyWatts: '忙碌功耗 (W)',
      lblIdleWatts: '闲置功耗 (W)',
      lblElectricityRate: '电价 (USD / kWh)',
      kpiProfitLabel: '净收益 / 亏损',
      kpiGrossLabel: '模拟总收入',
      kpiFeeLabel: '维护费支出',
      kpiBreakEvenLabel: '保本单价 / 请求',
      statusBadges: {
        profit: '盈利',
        loss: '亏损',
        breakeven: '保本',
        'zero-load-loss': '零负载 · 亏损',
        'zero-load-neutral': '零负载 · 持平',
        invalid: '输入无效'
      },
      breakdownHeading: '收入与成本构成',
      routeMarketplaceTag: '市场路径 (逐笔 1%)',
      routeDirectTag: '直连路径 (0% 费率)',
      legFeeLabel: '维护费',
      legBusyLabel: '忙碌电费',
      legIdleLabel: '闲置电费',
      legNetProfit: '净收益',
      legNetLoss: '净亏损',
      legNetZero: '净持平',
      powerHeading: '忙闲功耗与电费明细',
      statBusyEnergyLabel: '忙碌耗电',
      statIdleEnergyLabel: '闲置耗电',
      statTotalEnergyLabel: '总耗电量',
      statElecPerReqLabel: '单次均摊电费',
      compareHeading: '市场路径 vs 直连路径对比',
      thMetric: '指标',
      thMarketplace: '市场路径 (1%)',
      thDirect: '直连路径 (0%)',
      thDelta: '直连优势',
      rowGross: '模拟总收入',
      rowFeePerTrade: '单笔维护费',
      rowTotalFee: '总维护费',
      rowEffectiveFee: '实际费率 %',
      rowElectricity: '总电费',
      rowNetProfit: '净收益 / 亏损',
      rowBreakEven: '保本单价 / 请求',
      boundsHeading: '计价单位、假设、舍入与估算边界',
      bUnitsTitle: '计价单位',
      bUnitsBody: '1 模拟 USDC = 1,000,000 µUSDC（6 位小数，对齐 ERC-20 USDC 与 PeerCompute config/provider.simulated.toml）。功率单位为瓦 (W)，电量以整数 cWh（10⁻⁵ kWh）精确累计后展示为 kWh，时长精度为 0.01 小时。',
      bAssumptionsTitle: '关键假设',
      bAssumptionsBody: '假设电费换算按 1 USD = 1 模拟 USDC、所有请求单价一致、100% 正常确认结算（无拒收或超时退款），且忙/闲期间整机墙插功耗恒定。',
      bRoundingTitle: '整数舍入规则',
      bRoundingBody: '全部核心计算使用纯 BigInt 整数运算，无浮点误差。市场 1% 维护费按“逐笔”计算（默认向上取整 ceil，可切换 floor）后再乘请求总数。忙碌与闲置电费分别向上取整至 1 µUSDC，避免低估成本。保本价为使净收益 ≥ 0 的最小整数 µUSDC 单价。',
      bExcludedTitle: '未纳入模型（估算边界）',
      bExcludedBody: '不含硬件折旧、制冷/空调开销、网络/中继流量费、链上 Gas 或跨链手续费、税费、汇率滑点、宕机惩罚、买家拒收（五五分账）、退款、动态定价及真实市场需求。仅供本地虚构模拟，不构成任何收益承诺。',
      footerText: 'PeerCompute 本地模拟工具 · 仅虚构数据 · 不连接钱包、不涉及真实资产、不承诺收益。',
      errorBannerTitle: '请修正以下无效输入后再重新测算：',
      warningBannerTitle: '提示：',
      errors: {
        required: '此项为必填。',
        negative: '不允许输入负数。',
        invalid_format: '请输入普通十进制数字（不支持科学计数法或特殊符号）。',
        integer_only: '请输入整数。',
        too_many_decimals: '小数位数超出允许范围。',
        out_of_range: '数值超出允许范围。',
        busy_exceeds_online: '忙碌时长不能大于在线时长。',
        invalid_option: '选项无效。'
      },
      warnings: {
        zero_requests_with_busy_hours: '每日请求数为 0，但忙碌时长大于 0：本次估算仍会按忙碌功耗计入电费。',
        idle_watts_exceeds_busy_watts: '闲置功耗 (W) 高于忙碌功耗 (W)，请确认虚构参数是否符合预期。',
        micro_order_fee_amplification: '极小额订单费率放大：在逐笔向上取整 (ceil) 规则下，低于 0.000100 USDC 的单笔订单仍至少扣 0.000001 USDC，实际费率超过 1%。'
      },
      daysUnit: (d) => `${d} 天`,
      perDayAvg: (v) => `日均：${v} USDC`,
      microUnits: (v) => `${v} µUSDC`,
      feeSub: (perTrade, effPct) => `每笔 ${perTrade} µUSDC · 实际 ${effPct}`,
      beMarginAbove: (gap) => `高于保本价 +${gap} USDC`,
      beMarginBelow: (gap) => `低于保本价 ${gap} USDC`,
      beMarginExact: '恰好处于保本价',
      beUnavailable: '无请求（未定义）',
      totalReqsText: (n) => `共 ${n} 笔请求`,
      kwhText: (v) => `${v} kWh`,
      hoursText: (v) => `${v} h`,
      usdcText: (v) => `${v} USDC`,
      sameValue: '0.000000'
    }
  };

  const INPUT_FIELDS = [
    'priceUsdc',
    'requestsPerDay',
    'days',
    'onlineHoursPerDay',
    'busyHoursPerDay',
    'busyWatts',
    'idleWatts',
    'electricityUsdPerKwh'
  ];

  const state = {
    lang: 'en',
    preset: 'balanced',
    channel: 'marketplace',
    feeRounding: 'ceil'
  };

  function el(id) {
    return document.getElementById(id);
  }

  function applyQueryParams() {
    let params;
    try {
      params = new URLSearchParams(window.location.search);
    } catch (_e) {
      return;
    }
    const qLang = params.get('lang');
    if (qLang === 'zh' || qLang === 'en') {
      state.lang = qLang;
    }
    const qPreset = params.get('preset');
    if (qPreset && Object.prototype.hasOwnProperty.call(econ.PRESETS, qPreset)) {
      state.preset = qPreset;
    }
  }

  function loadPreset(presetKey) {
    const p = econ.PRESETS[presetKey];
    if (!p) return;
    state.preset = presetKey;
    state.channel = p.channel;
    state.feeRounding = p.feeRounding;
    for (const key of INPUT_FIELDS) {
      el(key).value = p[key];
    }
    syncButtonStates();
  }

  function readRawInputs() {
    const raw = {
      channel: state.channel,
      feeRounding: state.feeRounding
    };
    for (const key of INPUT_FIELDS) {
      raw[key] = el(key).value;
    }
    return raw;
  }

  function syncButtonStates() {
    document.querySelectorAll('.lang-btn').forEach((btn) => {
      btn.classList.toggle('is-active', btn.dataset.lang === state.lang);
    });
    document.querySelectorAll('.preset-btn').forEach((btn) => {
      btn.classList.toggle('is-active', btn.dataset.preset === state.preset);
    });
    document.querySelectorAll('[data-channel]').forEach((btn) => {
      const active = btn.dataset.channel === state.channel;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-checked', String(active));
    });
    document.querySelectorAll('[data-rounding]').forEach((btn) => {
      const active = btn.dataset.rounding === state.feeRounding;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-checked', String(active));
    });
  }

  function applyStaticCopy() {
    const t = I18N[state.lang];
    document.documentElement.lang = state.lang === 'zh' ? 'zh-CN' : 'en';
    document.title = t.docTitle;
    el('pageTitle').textContent = t.pageTitle;
    el('pageSubtitle').textContent = t.pageSubtitle;
    el('simBadge').textContent = t.simBadge;
    el('controlsHeading').textContent = t.controlsHeading;
    el('resetBtn').textContent = t.resetBtn;
    el('presetLabel').textContent = t.presetLabel;

    document.querySelectorAll('.preset-btn').forEach((btn) => {
      const k = btn.dataset.preset;
      if (t.presets[k]) btn.textContent = t.presets[k];
    });

    el('channelLabel').textContent = t.channelLabel;
    document.querySelector('[data-channel="marketplace"]').textContent = t.channelMarketplace;
    document.querySelector('[data-channel="direct"]').textContent = t.channelDirect;

    el('feeRoundingLabel').textContent = t.feeRoundingLabel;
    document.querySelector('[data-rounding="ceil"]').textContent = t.roundingCeil;
    document.querySelector('[data-rounding="floor"]').textContent = t.roundingFloor;
    el('feeRoundingHint').textContent = state.feeRounding === 'ceil'
      ? t.feeRoundingHintCeil
      : t.feeRoundingHintFloor;

    el('pricingSectionTitle').textContent = t.pricingSectionTitle;
    el('lblPriceUsdc').textContent = t.lblPriceUsdc;
    el('lblRequestsPerDay').textContent = t.lblRequestsPerDay;
    el('lblDays').textContent = t.lblDays;
    el('powerSectionTitle').textContent = t.powerSectionTitle;
    el('lblOnlineHours').textContent = t.lblOnlineHours;
    el('lblBusyHours').textContent = t.lblBusyHours;
    el('lblIdleHoursDerived').textContent = t.lblIdleHoursDerived;
    el('lblBusyWatts').textContent = t.lblBusyWatts;
    el('lblIdleWatts').textContent = t.lblIdleWatts;
    el('lblElectricityRate').textContent = t.lblElectricityRate;

    el('kpiProfitLabel').textContent = t.kpiProfitLabel;
    el('kpiGrossLabel').textContent = t.kpiGrossLabel;
    el('kpiFeeLabel').textContent = t.kpiFeeLabel;
    el('kpiBreakEvenLabel').textContent = t.kpiBreakEvenLabel;

    el('breakdownHeading').textContent = t.breakdownHeading;
    el('breakdownBasis').textContent = state.channel === 'marketplace'
      ? t.routeMarketplaceTag
      : t.routeDirectTag;
    el('legFeeLabel').textContent = t.legFeeLabel;
    el('legBusyLabel').textContent = t.legBusyLabel;
    el('legIdleLabel').textContent = t.legIdleLabel;

    el('powerHeading').textContent = t.powerHeading;
    el('statBusyEnergyLabel').textContent = t.statBusyEnergyLabel;
    el('statIdleEnergyLabel').textContent = t.statIdleEnergyLabel;
    el('statTotalEnergyLabel').textContent = t.statTotalEnergyLabel;
    el('statElecPerReqLabel').textContent = t.statElecPerReqLabel;

    el('compareHeading').textContent = t.compareHeading;
    el('thMetric').textContent = t.thMetric;
    el('thMarketplace').textContent = t.thMarketplace;
    el('thDirect').textContent = t.thDirect;
    el('thDelta').textContent = t.thDelta;
    el('rowGross').textContent = t.rowGross;
    el('rowFeePerTrade').textContent = t.rowFeePerTrade;
    el('rowTotalFee').textContent = t.rowTotalFee;
    el('rowEffectiveFee').textContent = t.rowEffectiveFee;
    el('rowElectricity').textContent = t.rowElectricity;
    el('rowNetProfit').textContent = t.rowNetProfit;
    el('rowBreakEven').textContent = t.rowBreakEven;

    el('boundsHeading').textContent = t.boundsHeading;
    el('bUnitsTitle').textContent = t.bUnitsTitle;
    el('bUnitsBody').textContent = t.bUnitsBody;
    el('bAssumptionsTitle').textContent = t.bAssumptionsTitle;
    el('bAssumptionsBody').textContent = t.bAssumptionsBody;
    el('bRoundingTitle').textContent = t.bRoundingTitle;
    el('bRoundingBody').textContent = t.bRoundingBody;
    el('bExcludedTitle').textContent = t.bExcludedTitle;
    el('bExcludedBody').textContent = t.bExcludedBody;
    el('footerText').textContent = t.footerText;
  }

  function clearFieldErrors() {
    for (const key of INPUT_FIELDS) {
      el(key).classList.remove('is-invalid');
      const errNode = document.querySelector(`[data-error-for="${key}"]`);
      if (errNode) errNode.textContent = '';
    }
  }

  function renderInvalidState(errors) {
    const t = I18N[state.lang];
    clearFieldErrors();

    const banner = el('errorBanner');
    banner.innerHTML = '';
    const title = document.createElement('strong');
    title.textContent = t.errorBannerTitle;
    banner.appendChild(title);

    const list = document.createElement('ul');
    for (const err of errors) {
      const msg = t.errors[err.code] || t.errors.invalid_format;
      const inputEl = el(err.field);
      if (inputEl) inputEl.classList.add('is-invalid');
      const errNode = document.querySelector(`[data-error-for="${err.field}"]`);
      if (errNode) errNode.textContent = msg;

      const li = document.createElement('li');
      const labelEl = document.querySelector(`label[for="${err.field}"]`);
      li.textContent = labelEl ? `${labelEl.textContent}: ${msg}` : msg;
      list.appendChild(li);
    }
    banner.appendChild(list);
    banner.classList.remove('hidden');
    el('warningBanner').classList.add('hidden');

    el('idleHoursDerived').textContent = '—';
    const badge = el('statusBadge');
    badge.className = 'status-badge status-invalid';
    badge.textContent = t.statusBadges.invalid;

    const resetIds = [
      'kpiNetProfit', 'kpiNetProfitSub',
      'kpiGross', 'kpiGrossSub',
      'kpiFee', 'kpiFeeSub',
      'kpiBreakEven', 'kpiBreakEvenSub',
      'legFeeVal', 'legBusyVal', 'legIdleVal', 'legNetVal',
      'statBusyEnergy', 'statBusyCost',
      'statIdleEnergy', 'statIdleCost',
      'statTotalEnergy', 'statTotalCost',
      'statElecPerReq', 'statTotalReqs',
      'cmpGrossMkt', 'cmpGrossDir', 'cmpGrossDel',
      'cmpFeeTradeMkt', 'cmpFeeTradeDir', 'cmpFeeTradeDel',
      'cmpTotalFeeMkt', 'cmpTotalFeeDir', 'cmpTotalFeeDel',
      'cmpEffFeeMkt', 'cmpEffFeeDir', 'cmpEffFeeDel',
      'cmpElecMkt', 'cmpElecDir', 'cmpElecDel',
      'cmpNetMkt', 'cmpNetDir', 'cmpNetDel',
      'cmpBeMkt', 'cmpBeDir', 'cmpBeDel'
    ];
    for (const id of resetIds) {
      el(id).textContent = '—';
    }
    el('kpiNetProfit').className = 'kpi-value tabular';
    ['segFee', 'segBusyElec', 'segIdleElec', 'segProfit', 'segLoss'].forEach((id) => {
      el(id).style.width = '0%';
    });
  }

  function percentBasisWidth(partBigInt, totalBigInt) {
    if (totalBigInt <= 0n || partBigInt <= 0n) return '0%';
    const bps = (partBigInt * 10_000n) / totalBigInt;
    return `${Number(bps) / 100}%`;
  }

  function render() {
    applyStaticCopy();
    const t = I18N[state.lang];
    const res = econ.calculateScenario(readRawInputs());

    if (!res.ok) {
      renderInvalidState(res.errors);
      return;
    }

    clearFieldErrors();
    el('errorBanner').classList.add('hidden');

    const warnBanner = el('warningBanner');
    if (res.warnings.length > 0) {
      warnBanner.innerHTML = '';
      const title = document.createElement('strong');
      title.textContent = t.warningBannerTitle;
      warnBanner.appendChild(title);
      const list = document.createElement('ul');
      for (const w of res.warnings) {
        const li = document.createElement('li');
        li.textContent = t.warnings[w] || w;
        list.appendChild(li);
      }
      warnBanner.appendChild(list);
      warnBanner.classList.remove('hidden');
    } else {
      warnBanner.classList.add('hidden');
    }

    const d = res.derived;
    const act = res.active;
    const mkt = res.marketplace;
    const dir = res.direct;
    const cmp = res.comparison;

    el('idleHoursDerived').textContent = t.hoursText(econ.formatCentiHours(d.idleCentiHours));
    el('powerPeriodTag').textContent = t.daysUnit(res.inputs.days.toString());

    // Status badge & primary KPI
    const badge = el('statusBadge');
    badge.className = `status-badge status-${act.status}`;
    badge.textContent = t.statusBadges[act.status];

    const netEl = el('kpiNetProfit');
    netEl.textContent = `${econ.formatMicroUsdc(act.netProfitMicroUsdc, { signed: true })} USDC`;
    netEl.className = 'kpi-value tabular ' + (
      act.netProfitMicroUsdc > 0n ? 'val-profit'
        : act.netProfitMicroUsdc < 0n ? 'val-loss'
          : 'val-neutral'
    );
    el('kpiNetProfitSub').textContent = t.perDayAvg(
      econ.formatMicroUsdc(act.dailyNetProfitMicroUsdc, { signed: true })
    );

    el('kpiGross').textContent = `${econ.formatMicroUsdc(act.grossRevenueMicroUsdc)} USDC`;
    el('kpiGrossSub').textContent = t.microUnits(econ.formatMicroUsdcExactInt(act.grossRevenueMicroUsdc));

    el('kpiFee').textContent = `${econ.formatMicroUsdc(act.totalFeeMicroUsdc)} USDC`;
    el('kpiFeeSub').textContent = t.feeSub(
      econ.formatMicroUsdcExactInt(act.feePerTradeMicroUsdc),
      econ.formatPercentFromRatio(act.totalFeeMicroUsdc, act.grossRevenueMicroUsdc, 2)
    );

    if (act.breakEvenPriceMicroUsdc === null) {
      el('kpiBreakEven').textContent = '—';
      el('kpiBreakEvenSub').textContent = t.beUnavailable;
    } else {
      el('kpiBreakEven').textContent = `${econ.formatMicroUsdc(act.breakEvenPriceMicroUsdc)} USDC`;
      if (act.breakEvenGapMicroUsdc > 0n) {
        el('kpiBreakEvenSub').textContent = t.beMarginAbove(econ.formatMicroUsdc(act.breakEvenGapMicroUsdc));
      } else if (act.breakEvenGapMicroUsdc < 0n) {
        el('kpiBreakEvenSub').textContent = t.beMarginBelow(econ.formatMicroUsdc(act.breakEvenGapMicroUsdc));
      } else {
        el('kpiBreakEvenSub').textContent = t.beMarginExact;
      }
    }

    // Breakdown bar (pure integer proportions)
    const totalOutflow = act.totalFeeMicroUsdc + d.busyElectricityMicroUsdc + d.idleElectricityMicroUsdc;
    const barDenom = act.grossRevenueMicroUsdc > totalOutflow ? act.grossRevenueMicroUsdc : totalOutflow;

    if (barDenom === 0n) {
      ['segFee', 'segBusyElec', 'segIdleElec', 'segProfit', 'segLoss'].forEach((id) => {
        el(id).style.width = '0%';
      });
    } else if (act.netProfitMicroUsdc >= 0n) {
      el('segFee').style.width = percentBasisWidth(act.totalFeeMicroUsdc, barDenom);
      el('segBusyElec').style.width = percentBasisWidth(d.busyElectricityMicroUsdc, barDenom);
      el('segIdleElec').style.width = percentBasisWidth(d.idleElectricityMicroUsdc, barDenom);
      el('segProfit').style.width = percentBasisWidth(act.netProfitMicroUsdc, barDenom);
      el('segLoss').style.width = '0%';
    } else {
      el('segFee').style.width = percentBasisWidth(act.totalFeeMicroUsdc, barDenom);
      el('segBusyElec').style.width = percentBasisWidth(d.busyElectricityMicroUsdc, barDenom);
      el('segIdleElec').style.width = percentBasisWidth(d.idleElectricityMicroUsdc, barDenom);
      el('segProfit').style.width = '0%';
      el('segLoss').style.width = '0%';
    }

    el('legFeeVal').textContent = t.usdcText(econ.formatMicroUsdc(act.totalFeeMicroUsdc));
    el('legBusyVal').textContent = t.usdcText(econ.formatMicroUsdc(d.busyElectricityMicroUsdc));
    el('legIdleVal').textContent = t.usdcText(econ.formatMicroUsdc(d.idleElectricityMicroUsdc));
    el('legNetVal').textContent = t.usdcText(econ.formatMicroUsdc(act.netProfitMicroUsdc, { signed: true }));

    const legNetDot = el('legNetDot');
    if (act.netProfitMicroUsdc > 0n) {
      legNetDot.className = 'dot dot-profit';
      el('legNetLabel').textContent = t.legNetProfit;
    } else if (act.netProfitMicroUsdc < 0n) {
      legNetDot.className = 'dot dot-loss';
      el('legNetLabel').textContent = t.legNetLoss;
    } else {
      legNetDot.className = 'dot dot-neutral';
      el('legNetLabel').textContent = t.legNetZero;
    }

    // Power panel
    el('statBusyEnergy').textContent = t.kwhText(econ.formatCwhAsKwh(d.busyCwhTotal, { decimals: 3 }));
    el('statBusyCost').textContent = t.usdcText(econ.formatMicroUsdc(d.busyElectricityMicroUsdc));
    el('statIdleEnergy').textContent = t.kwhText(econ.formatCwhAsKwh(d.idleCwhTotal, { decimals: 3 }));
    el('statIdleCost').textContent = t.usdcText(econ.formatMicroUsdc(d.idleElectricityMicroUsdc));
    el('statTotalEnergy').textContent = t.kwhText(econ.formatCwhAsKwh(d.totalCwhTotal, { decimals: 3 }));
    el('statTotalCost').textContent = t.usdcText(econ.formatMicroUsdc(d.totalElectricityMicroUsdc));
    el('statElecPerReq').textContent = d.electricityPerRequestMicroUsdc === null
      ? '—'
      : t.usdcText(econ.formatMicroUsdc(d.electricityPerRequestMicroUsdc));
    el('statTotalReqs').textContent = t.totalReqsText(econ.formatInteger(d.totalRequests));

    // Comparison table
    el('cmpGrossMkt').textContent = econ.formatMicroUsdc(mkt.grossRevenueMicroUsdc);
    el('cmpGrossDir').textContent = econ.formatMicroUsdc(dir.grossRevenueMicroUsdc);
    el('cmpGrossDel').textContent = t.sameValue;

    el('cmpFeeTradeMkt').textContent = t.microUnits(econ.formatMicroUsdcExactInt(mkt.feePerTradeMicroUsdc));
    el('cmpFeeTradeDir').textContent = t.microUnits(econ.formatMicroUsdcExactInt(dir.feePerTradeMicroUsdc));
    el('cmpFeeTradeDel').textContent = mkt.feePerTradeMicroUsdc > 0n
      ? `-${econ.formatMicroUsdcExactInt(mkt.feePerTradeMicroUsdc)} µUSDC`
      : '0 µUSDC';
    el('cmpFeeTradeDel').className = 'num tabular ' + (mkt.feePerTradeMicroUsdc > 0n ? 'delta-positive' : 'delta-zero');

    el('cmpTotalFeeMkt').textContent = econ.formatMicroUsdc(mkt.totalFeeMicroUsdc);
    el('cmpTotalFeeDir').textContent = econ.formatMicroUsdc(dir.totalFeeMicroUsdc);
    el('cmpTotalFeeDel').textContent = cmp.feeSavedByDirectMicroUsdc > 0n
      ? `-${econ.formatMicroUsdc(cmp.feeSavedByDirectMicroUsdc)}`
      : t.sameValue;
    el('cmpTotalFeeDel').className = 'num tabular ' + (cmp.feeSavedByDirectMicroUsdc > 0n ? 'delta-positive' : 'delta-zero');

    el('cmpEffFeeMkt').textContent = econ.formatPercentFromRatio(mkt.totalFeeMicroUsdc, mkt.grossRevenueMicroUsdc, 2);
    el('cmpEffFeeDir').textContent = econ.formatPercentFromRatio(dir.totalFeeMicroUsdc, dir.grossRevenueMicroUsdc, 2);
    el('cmpEffFeeDel').textContent = mkt.grossRevenueMicroUsdc === 0n
      ? '0.00%'
      : `-${econ.formatPercentFromRatio(mkt.totalFeeMicroUsdc, mkt.grossRevenueMicroUsdc, 2)}`;

    el('cmpElecMkt').textContent = econ.formatMicroUsdc(d.totalElectricityMicroUsdc);
    el('cmpElecDir').textContent = econ.formatMicroUsdc(d.totalElectricityMicroUsdc);
    el('cmpElecDel').textContent = t.sameValue;

    el('cmpNetMkt').textContent = econ.formatMicroUsdc(mkt.netProfitMicroUsdc, { signed: true });
    el('cmpNetDir').textContent = econ.formatMicroUsdc(dir.netProfitMicroUsdc, { signed: true });
    el('cmpNetDel').textContent = econ.formatMicroUsdc(cmp.netProfitDeltaMicroUsdc, { signed: true });
    el('cmpNetDel').className = 'num tabular ' + (cmp.netProfitDeltaMicroUsdc > 0n ? 'delta-positive' : 'delta-zero');

    if (mkt.breakEvenPriceMicroUsdc === null || dir.breakEvenPriceMicroUsdc === null) {
      el('cmpBeMkt').textContent = '—';
      el('cmpBeDir').textContent = '—';
      el('cmpBeDel').textContent = '—';
      el('cmpBeDel').className = 'num tabular delta-zero';
    } else {
      el('cmpBeMkt').textContent = econ.formatMicroUsdc(mkt.breakEvenPriceMicroUsdc);
      el('cmpBeDir').textContent = econ.formatMicroUsdc(dir.breakEvenPriceMicroUsdc);
      el('cmpBeDel').textContent = cmp.breakEvenDeltaMicroUsdc > 0n
        ? `-${econ.formatMicroUsdc(cmp.breakEvenDeltaMicroUsdc)}`
        : t.sameValue;
      el('cmpBeDel').className = 'num tabular ' + (cmp.breakEvenDeltaMicroUsdc > 0n ? 'delta-positive' : 'delta-zero');
    }
  }

  function bindEvents() {
    document.querySelectorAll('.lang-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.lang = btn.dataset.lang === 'zh' ? 'zh' : 'en';
        syncButtonStates();
        render();
      });
    });

    document.querySelectorAll('.preset-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        loadPreset(btn.dataset.preset);
        render();
      });
    });

    document.querySelectorAll('[data-channel]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.channel = btn.dataset.channel;
        state.preset = '';
        syncButtonStates();
        render();
      });
    });

    document.querySelectorAll('[data-rounding]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.feeRounding = btn.dataset.rounding;
        state.preset = '';
        syncButtonStates();
        render();
      });
    });

    for (const key of INPUT_FIELDS) {
      el(key).addEventListener('input', () => {
        state.preset = '';
        syncButtonStates();
        render();
      });
    }

    el('resetBtn').addEventListener('click', () => {
      loadPreset('balanced');
      render();
    });
  }

  applyQueryParams();
  loadPreset(state.preset);
  bindEvents();
  render();
}());
