import { createApp, h, ref } from 'vue'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import '../src/styles.css'
import DataTable from '../src/components/DataTable.vue'

const fixtures = () => [1, 2, 3].map(id => ({ id, name: `验收记录 ${id}`, state: 'pending' }))
createApp({ setup() {
  const rows = ref(fixtures())
  const selection = ref<any[]>([])
  const scope = ref('first')
  const page = ref(1)
  const replacements = ref(0)
  const controlled = ref(true)
  function replace() {
    replacements.value++
    rows.value = rows.value.map(row => ({ ...row, state: row.state === 'pending' ? 'completed' : 'pending' }))
  }
  const command = (label:string, onClick:()=>void) => h('button', {onClick,style:'padding:8px 12px'}, label)
  return () => h('main', {style:'padding:24px'}, [
    h('h1', {style:'font-size:20px'}, '表格选择回归验收'),
    h('div', {style:'display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px'}, [
      command('刷新数据',replace),
      command('反转顺序',()=>{rows.value=[...rows.value].reverse()}),
      command('切换筛选',()=>{scope.value=scope.value==='first'?'second':'first'}),
      command('下一页',()=>{page.value=page.value===1?2:1}),
      command('清除选择',()=>{selection.value=[]}),
      command('移除已选',()=>{const ids=new Set(selection.value.map(r=>r.id));rows.value=rows.value.filter(r=>!ids.has(r.id))}),
      command('重置数据',()=>{selection.value=[];rows.value=fixtures();page.value=1;scope.value='first'}),
      command('切换保留模式',()=>{selection.value=[];controlled.value=!controlled.value}),
    ]),
    h('p', {id:'fixtureSelection'}, `已选择 ${selection.value.length} 条：${selection.value.map(row=>`${row.id}:${row.state}`).join(', ')}`),
    h('p', {id:'fixtureRefresh'}, `刷新 ${replacements.value} 次`),
    h('p', {id:'fixtureMode'}, controlled.value?'保留选择':'普通选择'),
    h(DataTable, {rows:rows.value,columns:[{key:'name',label:'记录'},{key:'state',label:'状态',type:'status'}],selectable:true,
      selection:controlled.value?selection.value:undefined,selectionScope:scope.value,page:page.value,onSelection:(value:any[])=>{selection.value=value}}),
  ])
}}).use(ElementPlus).mount('#app')
