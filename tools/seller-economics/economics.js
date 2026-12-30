(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.PeerComputeSellerEconomics = api;
  }
}(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const MICRO_USDC_PER_USDC = 1_000_000n;
  const FEE_BPS = 100n;
  const BPS_DENOMINATOR = 10_000n;
  const CENTI_HOURS_PER_HOUR = 100n;
  const CWH_PER_KWH = 100_000n;

  const MAX_PRICE_MICRO_USDC = 1_000_000n * MICRO_USDC_PER_USDC;
  const MAX_REQUESTS_PER_DAY = 10_000_000n;
  const MIN_DAYS = 1n;
  const MAX_DAYS = 3_650n;
  const MAX_HOURS_CENTI = 2_400n;
  const MAX_WATTS = 100_000n;
  const MAX_ELECTRICITY_MICRO_USD_PER_KWH = 100n * MICRO_USDC_PER_USDC;

  const VALID_CHANNELS = new Set(['marketplace', 'direct']);
  const VALID_FEE_ROUNDINGS = new Set(['ceil', 'floor']);

  const PRESETS = Object.freeze({
    balanced: Object.freeze({
      channel: 'marketplace',
      feeRounding: 'ceil',
      priceUsdc: '0.250000',
      requestsPerDay: '120',
      days: '30',
      onlineHoursPerDay: '24.00',
      busyHoursPerDay: '6.00',
      busyWatts: '320',
      idleWatts: '45',
      electricityUsdPerKwh: '0.1500'
    }),
    zero_load: Object.freeze({
      channel: 'marketplace',
      feeRounding: 'ceil',
      priceUsdc: '0.250000',
      requestsPerDay: '0',
      days: '30',
      onlineHoursPerDay: '24.00',
      busyHoursPerDay: '0.00',
      busyWatts: '320',
      idleWatts: '40',
      electricityUsdPerKwh: '0.1800'
    }),
    micro_order: Object.freeze({
      channel: 'marketplace',
      feeRounding: 'ceil',
      priceUsdc: '0.000050',
      requestsPerDay: '5000',
      days: '30',
      onlineHoursPerDay: '24.00',
      busyHoursPerDay: '4.00',
      busyWatts: '180',
      idleWatts: '25',
      electricityUsdPerKwh: '0.1200'
    }),
    high_power_loss: Object.freeze({
      channel: 'marketplace',
      feeRounding: 'ceil',
      priceUsdc: '0.020000',
      requestsPerDay: '80',
      days: '30',
      onlineHoursPerDay: '24.00',
      busyHoursPerDay: '10.00',
      busyWatts: '650',
      idleWatts: '90',
      electricityUsdPerKwh: '0.3200'
    }),
    direct_free: Object.freeze({
      channel: 'direct',
      feeRounding: 'ceil',
      priceUsdc: '0.100000',
      requestsPerDay: '400',
      days: '30',
      onlineHoursPerDay: '24.00',
      busyHoursPerDay: '8.00',
      busyWatts: '280',
      idleWatts: '35',
      electricityUsdPerKwh: '0.1600'
    })
  });

  function pow10(exp) {
    let result = 1n;
    for (let i = 0; i < exp; i += 1) {
      result *= 10n;
    }
    return result;
  }

  function addThousandsSeparators(digitStr) {
    return digitStr.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  function ceilDiv(n, d) {
    if (d <= 0n) {
      throw new RangeError('Divisor must be positive');
    }
    if (n < 0n) {
      throw new RangeError('Dividend must be non-negative');
    }
    return n === 0n ? 0n : (n + d - 1n) / d;
  }

  function parseScaledNonNegative(rawValue, field, maxDecimals, minScaled, maxScaled) {
    if (typeof rawValue !== 'string') {
      return { ok: false, error: { field, code: 'invalid_format' } };
    }
    const trimmed = rawValue.trim();
    if (trimmed === '') {
      return { ok: false, error: { field, code: 'required' } };
    }
    if (trimmed.startsWith('-')) {
      return { ok: false, error: { field, code: 'negative' } };
    }
    if (/^[+]/.test(trimmed) || !/^\d+(?:\.\d+)?$/.test(trimmed)) {
      return { ok: false, error: { field, code: 'invalid_format' } };
    }
    const parts = trimmed.split('.');
    const intPart = parts[0];
    const fracPart = parts[1] || '';
    if (fracPart.length > maxDecimals) {
      return {
        ok: false,
        error: { field, code: maxDecimals === 0 ? 'integer_only' : 'too_many_decimals' }
      };
    }
    const paddedFrac = fracPart.padEnd(maxDecimals, '0');
    const scaled = BigInt(intPart) * pow10(maxDecimals) + (maxDecimals > 0 ? BigInt(paddedFrac) : 0n);
    if (scaled < minScaled || scaled > maxScaled) {
      return { ok: false, error: { field, code: 'out_of_range' } };
    }
    return { ok: true, value: scaled };
  }

  function parseNonNegativeInteger(rawValue, field, minValue, maxValue) {
    if (typeof rawValue !== 'string') {
      return { ok: false, error: { field, code: 'invalid_format' } };
    }
    const trimmed = rawValue.trim();
    if (trimmed === '') {
      return { ok: false, error: { field, code: 'required' } };
    }
    if (trimmed.startsWith('-')) {
      return { ok: false, error: { field, code: 'negative' } };
    }
    if (!/^\d+$/.test(trimmed)) {
      return {
        ok: false,
        error: { field, code: /^\d+\.\d+$/.test(trimmed) ? 'integer_only' : 'invalid_format' }
      };
    }
    const value = BigInt(trimmed);
    if (value < minValue || value > maxValue) {
      return { ok: false, error: { field, code: 'out_of_range' } };
    }
    return { ok: true, value };
  }

  function validateAndParseInputs(raw) {
    const errors = [];
    if (!raw || typeof raw !== 'object') {
      return { ok: false, errors: [{ field: 'form', code: 'invalid_format' }] };
    }

    const channel = raw.channel;
    if (typeof channel !== 'string' || !VALID_CHANNELS.has(channel)) {
      errors.push({ field: 'channel', code: 'invalid_option' });
    }

    const feeRounding = raw.feeRounding;
    if (typeof feeRounding !== 'string' || !VALID_FEE_ROUNDINGS.has(feeRounding)) {
      errors.push({ field: 'feeRounding', code: 'invalid_option' });
    }

    const priceRes = parseScaledNonNegative(
      raw.priceUsdc,
      'priceUsdc',
      6,
      0n,
      MAX_PRICE_MICRO_USDC
    );
    if (!priceRes.ok) errors.push(priceRes.error);

    const reqRes = parseNonNegativeInteger(
      raw.requestsPerDay,
      'requestsPerDay',
      0n,
      MAX_REQUESTS_PER_DAY
    );
    if (!reqRes.ok) errors.push(reqRes.error);

    const daysRes = parseNonNegativeInteger(
      raw.days,
      'days',
      MIN_DAYS,
      MAX_DAYS
    );
    if (!daysRes.ok) errors.push(daysRes.error);

    const onlineRes = parseScaledNonNegative(
      raw.onlineHoursPerDay,
      'onlineHoursPerDay',
      2,
      0n,
      MAX_HOURS_CENTI
    );
    if (!onlineRes.ok) errors.push(onlineRes.error);

    const busyRes = parseScaledNonNegative(
      raw.busyHoursPerDay,
      'busyHoursPerDay',
      2,
      0n,
      MAX_HOURS_CENTI
    );
    if (!busyRes.ok) errors.push(busyRes.error);

    if (onlineRes.ok && busyRes.ok && busyRes.value > onlineRes.value) {
      errors.push({ field: 'busyHoursPerDay', code: 'busy_exceeds_online' });
    }

    const busyWattsRes = parseNonNegativeInteger(
      raw.busyWatts,
      'busyWatts',
      0n,
      MAX_WATTS
    );
    if (!busyWattsRes.ok) errors.push(busyWattsRes.error);

    const idleWattsRes = parseNonNegativeInteger(
      raw.idleWatts,
      'idleWatts',
      0n,
      MAX_WATTS
    );
    if (!idleWattsRes.ok) errors.push(idleWattsRes.error);

    const elecRes = parseScaledNonNegative(
      raw.electricityUsdPerKwh,
      'electricityUsdPerKwh',
      6,
      0n,
      MAX_ELECTRICITY_MICRO_USD_PER_KWH
    );
    if (!elecRes.ok) errors.push(elecRes.error);

    if (errors.length > 0) {
      return { ok: false, errors };
    }

    const warnings = [];
    if (reqRes.value === 0n && busyRes.value > 0n) {
      warnings.push('zero_requests_with_busy_hours');
    }
    if (idleWattsRes.value > busyWattsRes.value) {
      warnings.push('idle_watts_exceeds_busy_watts');
    }
    if (channel === 'marketplace' && feeRounding === 'ceil' && priceRes.value > 0n && priceRes.value < 100n) {
      warnings.push('micro_order_fee_amplification');
    }

    return {
      ok: true,
      parsed: {
        channel,
        feeRounding,
        priceMicroUsdc: priceRes.value,
        requestsPerDay: reqRes.value,
        days: daysRes.value,
        onlineCentiHours: onlineRes.value,
        busyCentiHours: busyRes.value,
        busyWatts: busyWattsRes.value,
        idleWatts: idleWattsRes.value,
        electricityMicroUsdPerKwh: elecRes.value
      },
      warnings
    };
  }

  function feePerTrade(priceMicroUsdc, channel, feeRounding) {
    if (channel === 'direct' || priceMicroUsdc === 0n) {
      return 0n;
    }
    if (feeRounding === 'ceil') {
      return (priceMicroUsdc + 99n) / 100n;
    }
    return priceMicroUsdc / 100n;
  }

  function computeBreakEvenPrice(totalElectricityMicroUsdc, totalRequests, routeChannel, feeRounding) {
    if (totalRequests === 0n) {
      return null;
    }
    if (totalElectricityMicroUsdc === 0n) {
      return 0n;
    }
    const minNetPerRequest = ceilDiv(totalElectricityMicroUsdc, totalRequests);
    if (routeChannel === 'direct') {
      return minNetPerRequest;
    }
    if (feeRounding === 'ceil') {
      return ceilDiv(minNetPerRequest * 100n, 99n);
    }
    return minNetPerRequest + (minNetPerRequest - 1n) / 99n;
  }

  function calculateScenario(raw) {
    const validation = validateAndParseInputs(raw);
    if (!validation.ok) {
      return validation;
    }

    const p = validation.parsed;
    const idleCentiHours = p.onlineCentiHours - p.busyCentiHours;
    const totalRequests = p.requestsPerDay * p.days;

    const busyCwhPerDay = p.busyWatts * p.busyCentiHours;
    const idleCwhPerDay = p.idleWatts * idleCentiHours;
    const totalCwhPerDay = busyCwhPerDay + idleCwhPerDay;

    const busyCwhTotal = busyCwhPerDay * p.days;
    const idleCwhTotal = idleCwhPerDay * p.days;
    const totalCwhTotal = busyCwhTotal + idleCwhTotal;

    const busyElectricityPerDayMicroUsdc = ceilDiv(busyCwhPerDay * p.electricityMicroUsdPerKwh, CWH_PER_KWH);
    const idleElectricityPerDayMicroUsdc = ceilDiv(idleCwhPerDay * p.electricityMicroUsdPerKwh, CWH_PER_KWH);
    const totalElectricityPerDayMicroUsdc = busyElectricityPerDayMicroUsdc + idleElectricityPerDayMicroUsdc;

    const busyElectricityMicroUsdc = ceilDiv(busyCwhTotal * p.electricityMicroUsdPerKwh, CWH_PER_KWH);
    const idleElectricityMicroUsdc = ceilDiv(idleCwhTotal * p.electricityMicroUsdPerKwh, CWH_PER_KWH);
    const totalElectricityMicroUsdc = busyElectricityMicroUsdc + idleElectricityMicroUsdc;

    const electricityPerRequestMicroUsdc = totalRequests === 0n
      ? null
      : ceilDiv(totalElectricityMicroUsdc, totalRequests);

    function computeRoute(routeChannel) {
      const grossRevenueMicroUsdc = p.priceMicroUsdc * totalRequests;
      const feePerTradeMicroUsdc = feePerTrade(p.priceMicroUsdc, routeChannel, p.feeRounding);
      const totalFeeMicroUsdc = feePerTradeMicroUsdc * totalRequests;
      const netRevenueMicroUsdc = grossRevenueMicroUsdc - totalFeeMicroUsdc;
      const netProfitMicroUsdc = netRevenueMicroUsdc - totalElectricityMicroUsdc;
      const dailyNetProfitMicroUsdc = netProfitMicroUsdc / p.days;
      const effectiveFeeBpsTimes100 = grossRevenueMicroUsdc === 0n
        ? 0n
        : (totalFeeMicroUsdc * 1_000_000n) / grossRevenueMicroUsdc;
      const breakEvenPriceMicroUsdc = computeBreakEvenPrice(
        totalElectricityMicroUsdc,
        totalRequests,
        routeChannel,
        p.feeRounding
      );
      const breakEvenGapMicroUsdc = breakEvenPriceMicroUsdc === null
        ? null
        : p.priceMicroUsdc - breakEvenPriceMicroUsdc;

      let status;
      if (totalRequests === 0n) {
        status = totalElectricityMicroUsdc === 0n ? 'zero-load-neutral' : 'zero-load-loss';
      } else if (netProfitMicroUsdc > 0n) {
        status = 'profit';
      } else if (netProfitMicroUsdc === 0n) {
        status = 'breakeven';
      } else {
        status = 'loss';
      }

      return {
        channel: routeChannel,
        feePerTradeMicroUsdc,
        grossRevenueMicroUsdc,
        totalFeeMicroUsdc,
        netRevenueMicroUsdc,
        totalElectricityMicroUsdc,
        netProfitMicroUsdc,
        dailyNetProfitMicroUsdc,
        effectiveFeeBpsTimes100,
        electricityPerRequestMicroUsdc,
        breakEvenPriceMicroUsdc,
        breakEvenGapMicroUsdc,
        status
      };
    }

    const marketplace = computeRoute('marketplace');
    const direct = computeRoute('direct');
    const active = p.channel === 'marketplace' ? marketplace : direct;

    const comparison = {
      feeSavedByDirectMicroUsdc: marketplace.totalFeeMicroUsdc - direct.totalFeeMicroUsdc,
      netProfitDeltaMicroUsdc: direct.netProfitMicroUsdc - marketplace.netProfitMicroUsdc,
      breakEvenDeltaMicroUsdc: (marketplace.breakEvenPriceMicroUsdc !== null && direct.breakEvenPriceMicroUsdc !== null)
        ? marketplace.breakEvenPriceMicroUsdc - direct.breakEvenPriceMicroUsdc
        : null
    };

    return {
      ok: true,
      inputs: p,
      warnings: validation.warnings,
      derived: {
        idleCentiHours,
        totalRequests,
        busyCwhPerDay,
        idleCwhPerDay,
        totalCwhPerDay,
        busyCwhTotal,
        idleCwhTotal,
        totalCwhTotal,
        busyElectricityPerDayMicroUsdc,
        idleElectricityPerDayMicroUsdc,
        totalElectricityPerDayMicroUsdc,
        busyElectricityMicroUsdc,
        idleElectricityMicroUsdc,
        totalElectricityMicroUsdc,
        electricityPerRequestMicroUsdc
      },
      marketplace,
      direct,
      active,
      comparison
    };
  }

  function formatMicroUsdc(amountBigInt, options) {
    const opts = options || {};
    const signed = Boolean(opts.signed);
    const decimals = typeof opts.decimals === 'number' ? opts.decimals : 6;
    if (decimals < 0 || decimals > 6) {
      throw new RangeError('decimals must be between 0 and 6');
    }
    const isNegative = amountBigInt < 0n;
    const abs = isNegative ? -amountBigInt : amountBigInt;

    let displayAbs = abs;
    if (decimals < 6) {
      const drop = pow10(6 - decimals);
      displayAbs = (abs * 2n + drop) / (drop * 2n);
    }

    const scale = pow10(decimals);
    const intPart = displayAbs / scale;
    const fracPart = displayAbs % scale;
    const intStr = addThousandsSeparators(intPart.toString());
    const sign = isNegative ? '-' : (signed && amountBigInt > 0n ? '+' : '');
    if (decimals === 0) {
      return sign + intStr;
    }
    return sign + intStr + '.' + fracPart.toString().padStart(decimals, '0');
  }

  function formatMicroUsdcExactInt(amountBigInt) {
    const isNegative = amountBigInt < 0n;
    const absStr = (isNegative ? -amountBigInt : amountBigInt).toString();
    return (isNegative ? '-' : '') + addThousandsSeparators(absStr);
  }

  function formatCwhAsKwh(cwhBigInt, options) {
    const opts = options || {};
    const decimals = typeof opts.decimals === 'number' ? opts.decimals : 3;
    if (decimals < 0 || decimals > 5) {
      throw new RangeError('decimals must be between 0 and 5');
    }
    const isNegative = cwhBigInt < 0n;
    const abs = isNegative ? -cwhBigInt : cwhBigInt;
    const drop = pow10(5 - decimals);
    const rounded = decimals === 5 ? abs : (abs * 2n + drop) / (drop * 2n);
    const scale = pow10(decimals);
    const intPart = rounded / scale;
    const fracPart = rounded % scale;
    const sign = isNegative ? '-' : '';
    if (decimals === 0) {
      return sign + addThousandsSeparators(intPart.toString());
    }
    return sign + addThousandsSeparators(intPart.toString()) + '.' + fracPart.toString().padStart(decimals, '0');
  }

  function formatCentiHours(chBigInt) {
    const isNegative = chBigInt < 0n;
    const abs = isNegative ? -chBigInt : chBigInt;
    const intPart = abs / CENTI_HOURS_PER_HOUR;
    const fracPart = abs % CENTI_HOURS_PER_HOUR;
    return (isNegative ? '-' : '') + intPart.toString() + '.' + fracPart.toString().padStart(2, '0');
  }

  function formatPercentFromRatio(numeratorBigInt, denominatorBigInt, decimals) {
    const dec = typeof decimals === 'number' ? decimals : 2;
    if (denominatorBigInt === 0n) {
      return (0).toFixed(dec) + '%';
    }
    const isNegative = (numeratorBigInt < 0n) !== (denominatorBigInt < 0n);
    const num = numeratorBigInt < 0n ? -numeratorBigInt : numeratorBigInt;
    const den = denominatorBigInt < 0n ? -denominatorBigInt : denominatorBigInt;
    const scale = 100n * pow10(dec);
    const rounded = (num * scale * 2n + den) / (den * 2n);
    const div = pow10(dec);
    const intPart = rounded / div;
    const fracPart = rounded % div;
    const sign = isNegative ? '-' : '';
    if (dec === 0) {
      return sign + addThousandsSeparators(intPart.toString()) + '%';
    }
    return sign + addThousandsSeparators(intPart.toString()) + '.' + fracPart.toString().padStart(dec, '0') + '%';
  }

  function formatInteger(n) {
    const isNegative = n < 0n;
    const abs = isNegative ? -n : n;
    return (isNegative ? '-' : '') + addThousandsSeparators(abs.toString());
  }

  return {
    MICRO_USDC_PER_USDC,
    FEE_BPS,
    BPS_DENOMINATOR,
    CENTI_HOURS_PER_HOUR,
    CWH_PER_KWH,
    PRESETS,
    ceilDiv,
    feePerTrade,
    validateAndParseInputs,
    calculateScenario,
    formatMicroUsdc,
    formatMicroUsdcExactInt,
    formatCwhAsKwh,
    formatCentiHours,
    formatPercentFromRatio,
    formatInteger
  };
}));
