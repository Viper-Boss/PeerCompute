'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const econ = require('./economics.js');

function withOverrides(overrides) {
  return Object.assign({}, econ.PRESETS.balanced, overrides);
}

test('zero load with standby idle power yields zero-load-loss and null break-even', () => {
  const res = econ.calculateScenario({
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
  });

  assert.equal(res.ok, true);
  assert.equal(res.derived.totalRequests, 0n);
  assert.equal(res.derived.idleCwhTotal, 40n * 2400n * 30n);
  // 2,880,000 cWh = 28.8 kWh * 0.18 USD/kWh = 5.184 USD = 5,184,000 micro-USDC
  assert.equal(res.derived.totalElectricityMicroUsdc, 5_184_000n);
  assert.equal(res.active.grossRevenueMicroUsdc, 0n);
  assert.equal(res.active.totalFeeMicroUsdc, 0n);
  assert.equal(res.active.netProfitMicroUsdc, -5_184_000n);
  assert.equal(res.active.breakEvenPriceMicroUsdc, null);
  assert.equal(res.active.electricityPerRequestMicroUsdc, null);
  assert.equal(res.active.status, 'zero-load-loss');
  assert.equal(res.direct.status, 'zero-load-loss');
});

test('zero load with zero online hours yields zero-load-neutral and zero profit', () => {
  const res = econ.calculateScenario(withOverrides({
    requestsPerDay: '0',
    onlineHoursPerDay: '0.00',
    busyHoursPerDay: '0.00'
  }));

  assert.equal(res.ok, true);
  assert.equal(res.derived.totalElectricityMicroUsdc, 0n);
  assert.equal(res.active.netProfitMicroUsdc, 0n);
  assert.equal(res.active.breakEvenPriceMicroUsdc, null);
  assert.equal(res.active.status, 'zero-load-neutral');
});

test('zero requests with positive busy hours emits informational warning', () => {
  const res = econ.calculateScenario(withOverrides({
    requestsPerDay: '0',
    onlineHoursPerDay: '12.00',
    busyHoursPerDay: '2.00'
  }));

  assert.equal(res.ok, true);
  assert.ok(res.warnings.includes('zero_requests_with_busy_hours'));
});

test('tiny micro amounts handle ceil, floor, and direct per-trade fees accurately', () => {
  const cases = [
    { price: '0.000001', ceilFee: 1n, floorFee: 0n, warn: true },
    { price: '0.000050', ceilFee: 1n, floorFee: 0n, warn: true },
    { price: '0.000099', ceilFee: 1n, floorFee: 0n, warn: true },
    { price: '0.000100', ceilFee: 1n, floorFee: 1n, warn: false },
    { price: '0.000101', ceilFee: 2n, floorFee: 1n, warn: false }
  ];

  for (const tc of cases) {
    const ceilRes = econ.calculateScenario(withOverrides({
      channel: 'marketplace',
      feeRounding: 'ceil',
      priceUsdc: tc.price,
      requestsPerDay: '1000',
      days: '10',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));
    const floorRes = econ.calculateScenario(withOverrides({
      channel: 'marketplace',
      feeRounding: 'floor',
      priceUsdc: tc.price,
      requestsPerDay: '1000',
      days: '10',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));
    const directRes = econ.calculateScenario(withOverrides({
      channel: 'direct',
      feeRounding: 'ceil',
      priceUsdc: tc.price,
      requestsPerDay: '1000',
      days: '10',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));

    assert.equal(ceilRes.ok, true);
    assert.equal(ceilRes.active.feePerTradeMicroUsdc, tc.ceilFee, `ceil fee for ${tc.price}`);
    assert.equal(ceilRes.active.totalFeeMicroUsdc, tc.ceilFee * 10_000n, `per-trade multiplication for ${tc.price}`);
    assert.equal(
      ceilRes.warnings.includes('micro_order_fee_amplification'),
      tc.warn,
      `warning flag for ${tc.price}`
    );

    assert.equal(floorRes.ok, true);
    assert.equal(floorRes.active.feePerTradeMicroUsdc, tc.floorFee, `floor fee for ${tc.price}`);
    assert.equal(floorRes.active.totalFeeMicroUsdc, tc.floorFee * 10_000n);

    assert.equal(directRes.ok, true);
    assert.equal(directRes.active.feePerTradeMicroUsdc, 0n);
    assert.equal(directRes.active.totalFeeMicroUsdc, 0n);
  }
});

test('tiny positive electricity cost rounds up to 1 micro-USDC per component', () => {
  const res = econ.calculateScenario({
    channel: 'direct',
    feeRounding: 'ceil',
    priceUsdc: '0.000001',
    requestsPerDay: '1',
    days: '1',
    onlineHoursPerDay: '0.02',
    busyHoursPerDay: '0.01',
    busyWatts: '1',
    idleWatts: '1',
    electricityUsdPerKwh: '0.0001'
  });

  assert.equal(res.ok, true);
  assert.equal(res.derived.busyElectricityMicroUsdc, 1n);
  assert.equal(res.derived.idleElectricityMicroUsdc, 1n);
  assert.equal(res.derived.totalElectricityMicroUsdc, 2n);
  assert.equal(res.active.netProfitMicroUsdc, -1n);
  assert.equal(econ.formatMicroUsdc(res.active.netProfitMicroUsdc), '-0.000001');
});

test('invalid inputs are rejected with structured field errors', () => {
  const invalidCases = [
    { patch: { priceUsdc: '-0.01' }, field: 'priceUsdc', code: 'negative' },
    { patch: { priceUsdc: '0.1234567' }, field: 'priceUsdc', code: 'too_many_decimals' },
    { patch: { priceUsdc: '1e-3' }, field: 'priceUsdc', code: 'invalid_format' },
    { patch: { priceUsdc: 'NaN' }, field: 'priceUsdc', code: 'invalid_format' },
    { patch: { priceUsdc: 'Infinity' }, field: 'priceUsdc', code: 'invalid_format' },
    { patch: { priceUsdc: '   ' }, field: 'priceUsdc', code: 'required' },
    { patch: { priceUsdc: '1000000.000001' }, field: 'priceUsdc', code: 'out_of_range' },
    { patch: { requestsPerDay: '1.5' }, field: 'requestsPerDay', code: 'integer_only' },
    { patch: { requestsPerDay: '-5' }, field: 'requestsPerDay', code: 'negative' },
    { patch: { days: '0' }, field: 'days', code: 'out_of_range' },
    { patch: { days: '3651' }, field: 'days', code: 'out_of_range' },
    { patch: { days: '2.5' }, field: 'days', code: 'integer_only' },
    { patch: { onlineHoursPerDay: '24.01' }, field: 'onlineHoursPerDay', code: 'out_of_range' },
    { patch: { onlineHoursPerDay: '12.345' }, field: 'onlineHoursPerDay', code: 'too_many_decimals' },
    { patch: { onlineHoursPerDay: '10.00', busyHoursPerDay: '10.01' }, field: 'busyHoursPerDay', code: 'busy_exceeds_online' },
    { patch: { busyWatts: '100.5' }, field: 'busyWatts', code: 'integer_only' },
    { patch: { idleWatts: '-1' }, field: 'idleWatts', code: 'negative' },
    { patch: { electricityUsdPerKwh: '101' }, field: 'electricityUsdPerKwh', code: 'out_of_range' },
    { patch: { electricityUsdPerKwh: '0.1234567' }, field: 'electricityUsdPerKwh', code: 'too_many_decimals' },
    { patch: { channel: 'relay' }, field: 'channel', code: 'invalid_option' },
    { patch: { feeRounding: 'round' }, field: 'feeRounding', code: 'invalid_option' }
  ];

  for (const tc of invalidCases) {
    const res = econ.calculateScenario(withOverrides(tc.patch));
    assert.equal(res.ok, false, `expected failure for ${JSON.stringify(tc.patch)}`);
    assert.ok(
      res.errors.some((e) => e.field === tc.field && e.code === tc.code),
      `expected error {field:${tc.field}, code:${tc.code}}, got ${JSON.stringify(res.errors)}`
    );
  }
});

test('net loss and exact break-even invariant holds across boundary values', () => {
  // Set up 1 request/day, 1 day, busyWatts = 1000, busyHours = 1.00 (1 kWh), idle = 0
  // Then electricityMicroUsdPerKwh directly equals totalElectricityMicroUsdc == minNetPerRequest.
  const minNetValues = [1n, 98n, 99n, 100n, 101n, 198n, 199n, 250_000n];
  const modes = [
    { channel: 'direct', feeRounding: 'ceil' },
    { channel: 'marketplace', feeRounding: 'ceil' },
    { channel: 'marketplace', feeRounding: 'floor' }
  ];

  for (const mode of modes) {
    for (const minNet of minNetValues) {
      const elecStr = econ.formatMicroUsdc(minNet, { decimals: 6 }).replace(/,/g, '');
      const baseRes = econ.calculateScenario({
        channel: mode.channel,
        feeRounding: mode.feeRounding,
        priceUsdc: '0.000001',
        requestsPerDay: '1',
        days: '1',
        onlineHoursPerDay: '1.00',
        busyHoursPerDay: '1.00',
        busyWatts: '1000',
        idleWatts: '0',
        electricityUsdPerKwh: elecStr
      });

      assert.equal(baseRes.ok, true);
      assert.equal(baseRes.derived.totalElectricityMicroUsdc, minNet);
      const be = baseRes.active.breakEvenPriceMicroUsdc;
      assert.ok(be !== null && be >= 1n);

      const atBeStr = econ.formatMicroUsdc(be, { decimals: 6 }).replace(/,/g, '');
      const atBeRes = econ.calculateScenario({
        channel: mode.channel,
        feeRounding: mode.feeRounding,
        priceUsdc: atBeStr,
        requestsPerDay: '1',
        days: '1',
        onlineHoursPerDay: '1.00',
        busyHoursPerDay: '1.00',
        busyWatts: '1000',
        idleWatts: '0',
        electricityUsdPerKwh: elecStr
      });
      assert.ok(
        atBeRes.active.netProfitMicroUsdc >= 0n,
        `expected profit >= 0 at break-even ${be} for ${JSON.stringify(mode)} minNet=${minNet}, got ${atBeRes.active.netProfitMicroUsdc}`
      );

      const belowBeStr = econ.formatMicroUsdc(be - 1n, { decimals: 6 }).replace(/,/g, '');
      const belowBeRes = econ.calculateScenario({
        channel: mode.channel,
        feeRounding: mode.feeRounding,
        priceUsdc: belowBeStr,
        requestsPerDay: '1',
        days: '1',
        onlineHoursPerDay: '1.00',
        busyHoursPerDay: '1.00',
        busyWatts: '1000',
        idleWatts: '0',
        electricityUsdPerKwh: elecStr
      });
      assert.ok(
        belowBeRes.active.netProfitMicroUsdc < 0n,
        `expected loss < 0 below break-even ${be - 1n} for ${JSON.stringify(mode)} minNet=${minNet}, got ${belowBeRes.active.netProfitMicroUsdc}`
      );
      assert.equal(belowBeRes.active.status, 'loss');
    }
  }
});

test('marketplace vs direct comparison preserves exact algebraic identities', () => {
  const res = econ.calculateScenario(econ.PRESETS.balanced);
  assert.equal(res.ok, true);
  assert.equal(res.marketplace.feePerTradeMicroUsdc, 2_500n);
  assert.equal(res.direct.feePerTradeMicroUsdc, 0n);
  assert.equal(
    res.direct.netProfitMicroUsdc - res.marketplace.netProfitMicroUsdc,
    res.marketplace.totalFeeMicroUsdc
  );
  assert.equal(res.comparison.feeSavedByDirectMicroUsdc, res.marketplace.totalFeeMicroUsdc);
  assert.equal(res.comparison.netProfitDeltaMicroUsdc, res.marketplace.totalFeeMicroUsdc);
  assert.ok(res.direct.breakEvenPriceMicroUsdc <= res.marketplace.breakEvenPriceMicroUsdc);
});

test('large BigInt scenarios exceeding Number.MAX_SAFE_INTEGER stay exact', () => {
  const res = econ.calculateScenario({
    channel: 'marketplace',
    feeRounding: 'ceil',
    priceUsdc: '1000000.000000',
    requestsPerDay: '10000000',
    days: '100',
    onlineHoursPerDay: '24.00',
    busyHoursPerDay: '24.00',
    busyWatts: '1000',
    idleWatts: '0',
    electricityUsdPerKwh: '1.00'
  });

  assert.equal(res.ok, true);
  // 1e12 micro-USDC * 1e9 requests = 1e21 micro-USDC (far beyond Number.MAX_SAFE_INTEGER)
  const expectedGross = 1_000_000_000_000_000_000_000n;
  const expectedFee = 10_000_000_000_000_000_000n;
  assert.equal(res.active.grossRevenueMicroUsdc, expectedGross);
  assert.equal(res.active.totalFeeMicroUsdc, expectedFee);
  assert.equal(res.active.netRevenueMicroUsdc, expectedGross - expectedFee);
  assert.equal(res.active.effectiveFeeBpsTimes100, 10_000n);
});

test('negative, zero, and large formatting utilities are exact', () => {
  assert.equal(econ.formatMicroUsdc(-1n), '-0.000001');
  assert.equal(econ.formatMicroUsdc(-1_250_000n), '-1.250000');
  assert.equal(econ.formatMicroUsdc(0n), '0.000000');
  assert.equal(econ.formatMicroUsdc(0n, { signed: true }), '0.000000');
  assert.equal(econ.formatMicroUsdc(12_345_678n, { signed: true }), '+12.345678');
  assert.equal(econ.formatMicroUsdc(1_234_567_890_123n, { decimals: 2 }), '1,234,567.89');
  assert.equal(econ.formatCwhAsKwh(2_880_000n, { decimals: 3 }), '28.800');
  assert.equal(econ.formatCentiHours(1800n), '18.00');
  assert.equal(econ.formatPercentFromRatio(1n, 100n, 2), '1.00%');
  assert.equal(econ.formatPercentFromRatio(1n, 50n, 2), '2.00%');
  assert.equal(econ.formatPercentFromRatio(0n, 0n, 2), '0.00%');
  assert.equal(econ.formatPercentFromRatio(10_000n, 500_000n, 2), '2.00%');
});

test('all built-in fictional presets validate and match expected statuses', () => {
  const expected = {
    balanced: { status: 'profit', warning: null },
    zero_load: { status: 'zero-load-loss', warning: null },
    micro_order: { status: null, warning: 'micro_order_fee_amplification' },
    high_power_loss: { status: 'loss', warning: null },
    direct_free: { status: 'profit', warning: null, fee: 0n }
  };

  for (const [name, exp] of Object.entries(expected)) {
    const preset = econ.PRESETS[name];
    assert.ok(preset, `preset ${name} exists`);
    const res = econ.calculateScenario(preset);
    assert.equal(res.ok, true, `preset ${name} validates`);
    if (exp.status !== null) {
      assert.equal(res.active.status, exp.status, `preset ${name} status`);
    }
    if (exp.warning !== null) {
      assert.ok(res.warnings.includes(exp.warning), `preset ${name} warning ${exp.warning}`);
    }
    if (typeof exp.fee === 'bigint') {
      assert.equal(res.active.totalFeeMicroUsdc, exp.fee, `preset ${name} fee`);
    }
  }
});
