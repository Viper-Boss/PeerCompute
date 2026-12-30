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

test('contract floor fee matches floor(gross * 100 / 10000) for 0, 1, 50, 99, 100, 101, 199, 200 micro-USDC', () => {
  const cases = [
    { micro: '0.000000', expectedFee: 0n, warn: false },
    { micro: '0.000001', expectedFee: 0n, warn: true },
    { micro: '0.000050', expectedFee: 0n, warn: true },
    { micro: '0.000099', expectedFee: 0n, warn: true },
    { micro: '0.000100', expectedFee: 1n, warn: false },
    { micro: '0.000101', expectedFee: 1n, warn: false },
    { micro: '0.000199', expectedFee: 1n, warn: false },
    { micro: '0.000200', expectedFee: 2n, warn: false }
  ];

  for (const tc of cases) {
    const mktRes = econ.calculateScenario(withOverrides({
      channel: 'marketplace',
      priceUsdc: tc.micro,
      requestsPerDay: '1',
      days: '1',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));
    const dirRes = econ.calculateScenario(withOverrides({
      channel: 'direct',
      priceUsdc: tc.micro,
      requestsPerDay: '1',
      days: '1',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));

    assert.equal(mktRes.ok, true);
    assert.equal(mktRes.active.feePerTradeMicroUsdc, tc.expectedFee, `marketplace fee for ${tc.micro}`);
    assert.equal(mktRes.active.totalFeeMicroUsdc, tc.expectedFee, `marketplace total fee for 1 order of ${tc.micro}`);
    assert.equal(
      mktRes.warnings.includes('micro_order_fee_floor_zero'),
      tc.warn,
      `micro_order_fee_floor_zero warning for marketplace ${tc.micro}`
    );

    assert.equal(dirRes.ok, true);
    assert.equal(dirRes.active.feePerTradeMicroUsdc, 0n, `direct fee for ${tc.micro}`);
    assert.equal(dirRes.active.totalFeeMicroUsdc, 0n, `direct total fee for ${tc.micro}`);
    assert.equal(
      dirRes.warnings.includes('micro_order_fee_floor_zero'),
      false,
      `direct route must not emit micro_order_fee_floor_zero for ${tc.micro}`
    );
  }
});

test('multiple orders are truncated independently and never merged before fee calculation', () => {
  const cases = [
    // 50 micro-USDC * 10,000 = 500,000 gross; merged 1% would be 5,000, per-order floor is 0
    { price: '0.000050', requestsPerDay: '10000', expectedTotalFee: 0n },
    // 99 micro-USDC * 10,000 = 990,000 gross; merged 1% would be 9,900, per-order floor is 0
    { price: '0.000099', requestsPerDay: '10000', expectedTotalFee: 0n },
    // 199 micro-USDC * 10,000 = 1,990,000 gross; merged 1% would be 19,900, per-order floor is 10,000
    { price: '0.000199', requestsPerDay: '10000', expectedTotalFee: 10_000n },
    // 150 micro-USDC * 2 = 300 gross; merged 1% would be 3, per-order floor is 2
    { price: '0.000150', requestsPerDay: '2', expectedTotalFee: 2n }
  ];

  for (const tc of cases) {
    const res = econ.calculateScenario(withOverrides({
      channel: 'marketplace',
      priceUsdc: tc.price,
      requestsPerDay: tc.requestsPerDay,
      days: '1',
      onlineHoursPerDay: '0.00',
      busyHoursPerDay: '0.00'
    }));

    assert.equal(res.ok, true);
    assert.equal(
      res.active.totalFeeMicroUsdc,
      tc.expectedTotalFee,
      `non-merged floor fee for ${tc.requestsPerDay} orders at ${tc.price}`
    );
  }
});

test('tiny positive electricity cost rounds up to 1 micro-USDC per component', () => {
  const res = econ.calculateScenario({
    channel: 'direct',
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
    { patch: { channel: 'relay' }, field: 'channel', code: 'invalid_option' }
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

test('net loss and exact contract floor break-even boundary values hold', () => {
  // Set up 1 request/day, 1 day, busyWatts = 1000, busyHours = 1.00 (1 kWh), idle = 0
  // Then electricityMicroUsdPerKwh directly equals totalElectricityMicroUsdc == minNetPerRequest.
  const cases = [
    { minNet: 0n, expectedMktBe: 0n },
    { minNet: 1n, expectedMktBe: 1n },
    { minNet: 50n, expectedMktBe: 50n },
    { minNet: 98n, expectedMktBe: 98n },
    { minNet: 99n, expectedMktBe: 99n },
    { minNet: 100n, expectedMktBe: 101n },
    { minNet: 101n, expectedMktBe: 102n },
    { minNet: 198n, expectedMktBe: 199n },
    { minNet: 199n, expectedMktBe: 201n },
    { minNet: 200n, expectedMktBe: 202n },
    { minNet: 201n, expectedMktBe: 203n },
    { minNet: 250_000n, expectedMktBe: 252_525n }
  ];

  for (const tc of cases) {
    const elecStr = econ.formatMicroUsdc(tc.minNet, { decimals: 6 }).replace(/,/g, '');
    for (const channel of ['direct', 'marketplace']) {
      const baseRes = econ.calculateScenario({
        channel,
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
      assert.equal(baseRes.derived.totalElectricityMicroUsdc, tc.minNet);
      const expectedBe = channel === 'direct' ? tc.minNet : tc.expectedMktBe;
      assert.equal(
        baseRes.active.breakEvenPriceMicroUsdc,
        expectedBe,
        `expected break-even ${expectedBe} for ${channel} minNet=${tc.minNet}`
      );

      if (tc.minNet >= 1n) {
        const atBeStr = econ.formatMicroUsdc(expectedBe, { decimals: 6 }).replace(/,/g, '');
        const atBeRes = econ.calculateScenario({
          channel,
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
          `expected profit >= 0 at break-even ${expectedBe} for ${channel} minNet=${tc.minNet}, got ${atBeRes.active.netProfitMicroUsdc}`
        );

        const belowBeStr = econ.formatMicroUsdc(expectedBe - 1n, { decimals: 6 }).replace(/,/g, '');
        const belowBeRes = econ.calculateScenario({
          channel,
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
          `expected loss < 0 below break-even ${expectedBe - 1n} for ${channel} minNet=${tc.minNet}, got ${belowBeRes.active.netProfitMicroUsdc}`
        );
        assert.equal(belowBeRes.active.status, 'loss');
      }
    }
  }
});

test('multi-request break-even boundary holds under contract floor fee', () => {
  // 3 requests/day, 1 day, 1 kWh * 0.000298 USD/kWh = 298 micro-USDC total electricity
  // minNet = ceil(298 / 3) = 100 micro-USDC -> marketplace floor break-even = 101 micro-USDC
  const atBeRes = econ.calculateScenario({
    channel: 'marketplace',
    priceUsdc: '0.000101',
    requestsPerDay: '3',
    days: '1',
    onlineHoursPerDay: '1.00',
    busyHoursPerDay: '1.00',
    busyWatts: '1000',
    idleWatts: '0',
    electricityUsdPerKwh: '0.000298'
  });
  assert.equal(atBeRes.ok, true);
  assert.equal(atBeRes.derived.totalElectricityMicroUsdc, 298n);
  assert.equal(atBeRes.active.breakEvenPriceMicroUsdc, 101n);
  // 3 * (101 - 1) - 298 = +2 micro-USDC
  assert.equal(atBeRes.active.netProfitMicroUsdc, 2n);

  const belowBeRes = econ.calculateScenario({
    channel: 'marketplace',
    priceUsdc: '0.000100',
    requestsPerDay: '3',
    days: '1',
    onlineHoursPerDay: '1.00',
    busyHoursPerDay: '1.00',
    busyWatts: '1000',
    idleWatts: '0',
    electricityUsdPerKwh: '0.000298'
  });
  assert.equal(belowBeRes.ok, true);
  // 3 * (100 - 1) - 298 = -1 micro-USDC
  assert.equal(belowBeRes.active.netProfitMicroUsdc, -1n);
  assert.equal(belowBeRes.active.status, 'loss');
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

test('all built-in fictional presets validate and match expected contract floor figures', () => {
  const balanced = econ.calculateScenario(econ.PRESETS.balanced);
  assert.equal(balanced.ok, true);
  assert.equal(balanced.active.status, 'profit');
  assert.equal(balanced.active.totalFeeMicroUsdc, 9_000_000n);
  assert.equal(balanced.active.netProfitMicroUsdc, 878_715_000n);
  assert.equal(balanced.active.breakEvenPriceMicroUsdc, 3_447n);

  const zeroLoad = econ.calculateScenario(econ.PRESETS.zero_load);
  assert.equal(zeroLoad.ok, true);
  assert.equal(zeroLoad.active.status, 'zero-load-loss');
  assert.equal(zeroLoad.active.breakEvenPriceMicroUsdc, null);

  const microOrder = econ.calculateScenario(econ.PRESETS.micro_order);
  assert.equal(microOrder.ok, true);
  assert.equal(microOrder.active.feePerTradeMicroUsdc, 0n);
  assert.equal(microOrder.active.totalFeeMicroUsdc, 0n);
  assert.equal(microOrder.active.netProfitMicroUsdc, 3_108_000n);
  assert.equal(microOrder.active.breakEvenPriceMicroUsdc, 30n);
  assert.ok(microOrder.warnings.includes('micro_order_fee_floor_zero'));

  const highPowerLoss = econ.calculateScenario(econ.PRESETS.high_power_loss);
  assert.equal(highPowerLoss.ok, true);
  assert.equal(highPowerLoss.active.status, 'loss');
  assert.equal(highPowerLoss.active.netProfitMicroUsdc, -26_976_000n);
  assert.equal(highPowerLoss.active.breakEvenPriceMicroUsdc, 31_353n);

  const directFree = econ.calculateScenario(econ.PRESETS.direct_free);
  assert.equal(directFree.ok, true);
  assert.equal(directFree.active.status, 'profit');
  assert.equal(directFree.active.totalFeeMicroUsdc, 0n);
});
