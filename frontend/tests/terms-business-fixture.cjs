// Business-flow suites assume consent. The real modal and pre-lookup gate
// are covered by redemption-terms.browser.mjs.
exports.mockAcceptedTerms = async function mockAcceptedTerms(page) {
  await page.route('**/static/js/redemption-terms.mjs?*', route => route.fulfill({
    contentType: 'text/javascript',
    body: `export function verifyCardWithTerms(code, extra = {}) {
      return fetch('/redeem/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...extra, code, terms_version: 'redemption-terms-v4', terms_accepted: true }) });
    }`,
  }));
};
