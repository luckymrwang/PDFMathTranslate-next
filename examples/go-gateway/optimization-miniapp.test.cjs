const assert = require('node:assert/strict')
const path = require('node:path')
const root = path.resolve(process.argv[2])
const { pageNumbers } = require(path.join(root, 'utils/optimization'))
assert.deepEqual(pageNumbers('5、3, 5-8，10', 60, 15), [3,5,6,7,8,10])
for (const invalid of ['', '1,,3','0','6-4','1-6','11','1.5']) {
  assert.throws(() => pageNumbers(invalid, 10, 5))
}
const Module = require('node:module')
const original = Module.prototype.require
let page, submitted, opened
const api = {
  async optimization(id, data) {
    if (data) submitted = data
    return {state:'pending'}
  },
  async downloadAndOpen({url}) { opened = url }
}
global.wx = { showLoading(){}, hideLoading(){}, requestSubscribeMessage: async () => ({msg:'accept'}) }
global.Page = config => { page = config }
Module.prototype.require = function (id) {
  if (id === '../../utils/api') return api
  if (id === '../../utils/optimization') return { pageNumbers }
  if (id.startsWith('../../')) return {}
  return original.call(this, id)
}
require(path.join(root, 'pages/preview/preview.js'))
Module.prototype.require = original
page.setData = function (fields) { Object.assign(this.data, fields) }
page.job = { id:'job', monoUrl:'proxy:/original' }
page.optSeq = 0
page.data.opt = { state:'available', template:'msg', pages:1, limit:1 }
;(async () => {
  await page.applyOptimization({detail:{value:{issues:['ocr'],notify:true}}})
  assert.deepEqual(submitted.pages,[1])
  assert.equal(submitted.template,'msg')
  page.data.opt = {state:'ready'}
  await page.openTranslation()
  assert.equal(opened,'/api/translate/job/optimized-mono')
  page.data.original = true
  await page.openTranslation()
  assert.equal(opened,'/original')
  console.log('PASS: page selection, subscription, optimized and original downloads')
})().catch(err => { console.error(err); process.exitCode = 1 })
