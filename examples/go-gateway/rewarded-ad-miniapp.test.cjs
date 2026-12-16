// node rewarded-ad-miniapp.test.cjs /absolute/path/to/pdftranslate
const assert = require('node:assert/strict')
const path = require('node:path')
const root = path.resolve(process.argv[2])
const shown = []
let ended = false, fail = false
global.wx = {
  getAccountInfoSync: () => ({ miniProgram: { envVersion: 'develop' } }),
  createRewardedVideoAd({ adUnitId }) {
    let close
    return {
      onClose(fn) { close = fn },
      offClose() { close = null },
      onError() {}, offError() {}, async load() {},
      async show() {
        shown.push(adUnitId)
        if (fail) throw new Error('no fill')
        close({ isEnded: ended })
      },
    }
  },
}
const { rewardedAdUnits: units } = require(path.join(root, 'config'))
const { createRewardedAd } = require(path.join(root, 'utils/rewarded-ad'))
async function test() {
  const wallet = { first_ad: true, ad_views: 0, ad_reward: 10, ad_limit: 5 }
  const page = () => createRewardedAd(units, async () => wallet)
  const home = page(), preview = page()
  assert.equal(await home.play(), false)
  fail = true
  await assert.rejects(home.play(), /no fill/)
  fail = false
  ended = true
  assert.equal(await home.play(), true)
  assert.deepEqual(shown, Array(4).fill('adunit-dc2c0ee6d6b53632'))
  wallet.first_ad = false
  wallet.ad_views = 1
  assert.equal(await preview.play(), true)
  wallet.ad_views = 0
  assert.equal(await home.play(), true)
  wallet.ad_views = 1
  assert.equal(await home.play(), true)
  assert.deepEqual(shown.slice(4), [units.repeat, units.first, units.repeat])
  assert.equal(units.repeat, 'adunit-3393a9571b328cf6')
  wallet.ad_views = 5
  await assert.rejects(home.play())
  assert.equal(shown.length, 7)
  home.destroy()
  preview.destroy()
}
test().catch(err => { console.error(err); process.exitCode = 1 })
