"""Build a reviewed UI overlay without replacing deployment-specific business code."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


SHARED_FILES = (
    "src/styles.css", "src/components/TablePanel.vue",
    "src/components/FormDialog.vue", "src/components/SmsProviderPanel.vue",
    "src/views/Teams.vue", "src/views/ResourceView.vue", "src/core/forms.ts",
)


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise ValueError("Reviewed source changed; inspect before preparing an overlay")
    return source.replace(before, after, 1)


def between(source, start, end):
    return source[source.index(start):source.index(end, source.index(start))]


def merge_accounts(live, local):
    # Preserve inventory actions, executor fields and SMS_PENDING handling verbatim.
    for marker in ("'json_accounts'", "row.error_code !== 'SMS_PENDING'",
                   "async function addPhone()", "async function joinWorkspace()"):
        if marker not in live:
            raise ValueError("This overlay requires the reviewed account-inventory UI")
    merged = replace_once(
        live, "import TablePanel from '../components/TablePanel.vue'",
        "import TablePanel from '../components/TablePanel.vue'\n"
        "import SmsProviderPanel from '../components/SmsProviderPanel.vue'",
    )
    merged = replace_once(
        merged, "const actionBusy = ref(false)",
        "const actionBusy = ref(false)\nconst smsDirty = ref(false)\nconst smsBusy = ref(false)",
    )
    merged = replace_once(
        merged, "const response = await request('/admin/json-assets/runtime-config')",
        "const response = await request('/admin/json-assets/runtime-config')\n"
        "    smsDirty.value = false\n    smsBusy.value = false",
    )
    merged = replace_once(
        merged, "{ register: '注册配置', proxy: '网络代理', sms: 'SMS 接码' }",
        "{ register: '注册配置', proxy: '网络代理', sms: 'SMS 接码', catalogue: '平台查询' }",
    )
    old_proxy = between(merged, "      ...[select('proxy_mode'", "      ...[select('sms_platform'")
    new_proxy = between(local, "      { ...select('proxy_mode'", "      ...response.configured_secrets")
    merged = replace_once(merged, old_proxy, new_proxy)
    merged = replace_once(
        merged, "includeHidden: true, values: { ...response.config",
        "includeHidden: true, transientFields: ['_group'], "
        "extraDirty: () => smsDirty.value, extraBusy: () => smsBusy.value, values: { ...response.config",
    )
    merged = replace_once(
        merged, "      const { _group, ...payload } = values",
        "      if (smsDirty.value) throw new Error('平台查询有未保存的更改，请先保存平台设置')\n"
        "      const { _group, ...payload } = values",
    )
    old_filter = between(merged, '      <form class="toolbar"', "      </form>")
    new_filter = between(local, '      <form class="filter-bar"', "      </form>")
    merged = replace_once(merged, old_filter, new_filter)
    merged = replace_once(
        merged, "{ jobs: '注册任务', assets: '账号库存', history: '运行记录' }",
        "{ jobs: '注册任务', accounts: '账号库存', assets: 'JSON 资产', history: '运行记录' }",
    )
    merged = replace_once(
        merged, 'v-else-if="selected.length" :icon="Delete"',
        'v-else-if="selected.length && [\'jobs\', \'history\'].includes(section)" :icon="Delete"',
    )
    old_dialog = '    <FormDialog :spec="form" @close="form = null" @saved="saved" />'
    # This legacy overlay only adds the catalogue. Copying the current full
    # dialog would also copy proxy/task handlers absent from the live script.
    new_dialog = '''    <FormDialog :spec="form" @close="form = null" @saved="saved">
      <template #extra="{ model }">
        <SmsProviderPanel v-if="model._group === 'catalogue'" :active="true" @dirty="smsDirty = $event" @busy="smsBusy = $event" />
      </template>
      <template #footer="{ model, busy, close, save }">
        <el-button :disabled="busy" @click="close">取消</el-button>
        <el-button v-if="model._group !== 'catalogue'" type="primary" :loading="busy" @click="save">保存</el-button>
      </template>
    </FormDialog>
'''
    merged = replace_once(merged, old_dialog + "\n", new_dialog)
    return merged


def prepare(review, repo, output):
    inventory = json.loads((review / "inventory.json").read_text(encoding="utf-8"))
    live = review / "host/frontend"
    local = repo / "frontend"
    if output.exists():
        raise ValueError("Choose a fresh output directory; existing files will not be overwritten")
    names = [name for name in inventory["frontend"]
             if name.startswith("frontend/src/") or name in {
                 "frontend/index.html", "frontend/package.json", "frontend/vite.config.ts",
             }]
    for name in names:
        source = review / "host" / name
        if hashlib.sha256(source.read_bytes()).hexdigest() != inventory["frontend"][name]:
            raise ValueError(f"Review snapshot changed: {name}")
    for name in names:
        relative = Path(name).relative_to("frontend")
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(live / relative, target)
    shutil.copyfile(local / "tsconfig.json", output / "tsconfig.json")
    for name in SHARED_FILES:
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local / name, target)
    account = output / "src/views/Accounts.vue"
    account.write_text(merge_accounts(
        (live / "src/views/Accounts.vue").read_text(encoding="utf-8"),
        (local / "src/views/Accounts.vue").read_text(encoding="utf-8"),
    ), encoding="utf-8")
    manifest = {
        "mode": "reviewed-ui-only-business-code-preserved",
        "baseline": inventory["frontend"],
        "files": {f"frontend/{p.relative_to(output).as_posix()}":
                  hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in output.rglob("*") if p.is_file()},
    }
    (output / "overlay-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(output), "files": len(manifest["files"])}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.review.resolve(), Path(__file__).resolve().parents[1], args.output.resolve())
