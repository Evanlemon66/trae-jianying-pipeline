# -*- coding: utf-8 -*-
"""回归用例：stream_manifest clean 的开关与保护区（全部用临时目录，不碰真实剧）。

覆盖：
  ① 默认 clean：删 jycache + workdir + 成品 bundle，**不删草稿**
  ② --include-drafts 才删草稿
  ③ --require-receipts：缺回执整剧跳过；有回执才放行
  ④ --dry-run：零删除，清单与合计正确
  ⑤ 保护区断言：源目录 / _broken / cover_job 路径被跳过并告警
  ⑥ --intermediates-only：只清中间产物，成品与草稿都不动（成品存在/不存在两态）
  ⑦ 封面缺件只作提示不阻断；缺 mp4 / progress 未完成才中止（dry-run 降级告警，
     有回执时按台账与磁盘不一致中止）

运行：python tests\\test_stream_clean.py
"""
import contextlib, io, json, os, shutil, sys, tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "pipeline"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stream_manifest as sm  # noqa: E402
from bundle_fixture import make_bundle  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def run_clean(name, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = sm.clean(name, **kw)
    return rc, buf.getvalue()


TMP = os.path.join(tempfile.gettempdir(), "stream_clean_test")
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
sm.MANIFEST_DIR = os.path.join(TMP, "manifests")


def make_series(name, *, with_receipt=False):
    """造一部剧：源目录 + jycache + cover_job + 成品 bundle + 草稿 + pipeline workdir。"""
    src = os.path.join(TMP, name, "系列源目录")
    os.makedirs(os.path.join(src, "cover_job", "06_publish", "receipts"), exist_ok=True)
    jy = os.path.join(src, "__jycache__")
    os.makedirs(jy, exist_ok=True)
    with open(os.path.join(jy, "a.bin"), "wb") as f:
        f.write(b"x" * 4096)
    work = os.path.join(TMP, f"pipeline/_work_{name}_deadbeef")
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, "b.bin"), "wb") as f:
        f.write(b"y" * 8192)
    bundle = os.path.join(TMP, "L", name)
    make_bundle(bundle, name)
    draft = os.path.join(TMP, "drafts", name)
    os.makedirs(draft, exist_ok=True)
    with open(os.path.join(draft, "draft_content.json"), "wb") as f:
        f.write(b"d" * 2048)
    if with_receipt:
        with open(os.path.join(src, "cover_job", "06_publish", "receipts", "youtube.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"platform": "youtube", "status": "published",
                       "video_id": "abc123", "url": "https://youtu.be/abc123"}, f)
    sm.record(name, source_dir=src, jycache_dir=jy, workdir=work,
              export_file=os.path.join(bundle, f"{name}.mp4"), draft_dir=draft)
    return {"src": src, "jy": jy, "work": work, "bundle": bundle, "draft": draft}


print("\n== ① 默认 clean：删中间产物+成品，保留草稿 ==")
p = make_series("showA")
rc, out = run_clean("showA")
check("返回 0", rc == 0, rc)
check("jycache 已删", not os.path.exists(p["jy"]))
check("workdir 已删", not os.path.exists(p["work"]))
check("成品 bundle 已删", not os.path.exists(p["bundle"]))
check("草稿保留", os.path.exists(p["draft"]))
check("源目录保留", os.path.exists(p["src"]))
check("manifest 记录保留", os.path.exists(sm._manifest_path("showA")))
check("输出含已删行", "[已删] export_bundle" in out, out)
check("输出含 dry-run 提示", "--dry-run" in out, out)

print("\n== ② --include-drafts 才删草稿 ==")
p = make_series("showB")
rc, out = run_clean("showB", include_drafts=True)
check("返回 0", rc == 0, rc)
check("草稿已删", not os.path.exists(p["draft"]))
check("输出单独标注 draft_dir", "[已删] draft_dir" in out, out)

print("\n== ③ --require-receipts ==")
p = make_series("showC", with_receipt=False)
rc, out = run_clean("showC", require_receipts=True)
check("缺回执 → 整剧跳过（rc=1）", rc == 1, rc)
check("跳过后 jycache 未删", os.path.exists(p["jy"]))
check("跳过后 workdir 未删", os.path.exists(p["work"]))
check("跳过后成品未删", os.path.exists(p["bundle"]))
check("输出含跳过原因", "[跳过] 严格模式未通过" in out, out)
p = make_series("showD", with_receipt=True)
rc, out = run_clean("showD", require_receipts=True)
check("有回执 → 放行（rc=0）", rc == 0, rc)
check("放行后 jycache 已删", not os.path.exists(p["jy"]))
check("输出含回执校验通过", "[通过] 回执校验" in out, out)

print("\n== ④ --dry-run 零删除 ==")
p = make_series("showE")
rc, out = run_clean("showE", dry_run=True)
check("返回 0", rc == 0, rc)
check("jycache 仍在", os.path.exists(p["jy"]))
check("workdir 仍在", os.path.exists(p["work"]))
check("成品仍在", os.path.exists(p["bundle"]))
check("输出标记计划", "[计划]" in out, out)
check("输出含合计", "合计:" in out, out)
check("输出含 dry-run 说明", "未执行任何删除" in out, out)

print("\n== ⑤ 保护区断言 ==")
src = os.path.join(TMP, "showF", "系列源目录")
os.makedirs(os.path.join(src, "cover_job", "06_publish", "receipts"), exist_ok=True)
broken = os.path.join(TMP, "_broken")
# 保护区判定的前提是成品本身合法：三件套齐全，走到路径保护分支而不是先被校验拦下
make_bundle(broken, "bad", mp4_bytes=1024)
inside_job = os.path.join(src, "cover_job", "__jycache__")
os.makedirs(inside_job, exist_ok=True)
sm.record("showF", source_dir=src, workdir=src,
          export_file=os.path.join(broken, "bad.mp4"), jycache_dir=inside_job,
          draft_dir=os.path.join(TMP, "drafts", "showF"))
rc, out = run_clean("showF")
check("返回 0（仅跳过）", rc == 0, rc)
check("源目录被保护", os.path.exists(src))
check("_broken 被保护", os.path.exists(os.path.join(broken, "bad.mp4")))
check("cover_job 内路径被保护", os.path.exists(inside_job))
check("告警：等于源视频目录", "等于源视频目录" in out, out)
check("告警：_broken", "_broken" in out, out)
check("告警：cover_job", "cover_job 正式产物区" in out, out)
check("无任何 [已删]", "[已删]" not in out, out)

print("\n== ⑥ --intermediates-only：成品与草稿都不删 ==")
p = make_series("showG")
rc, out = run_clean("showG", intermediates_only=True)
check("返回 0", rc == 0, rc)
check("jycache 已删", not os.path.exists(p["jy"]))
check("workdir 已删", not os.path.exists(p["work"]))
check("成品保留", os.path.exists(p["bundle"]))
check("草稿保留", os.path.exists(p["draft"]))
check("输出含模式说明", "intermediates-only" in out, out)
check("无成品删除行", "[已删] export_bundle" not in out, out)
check("仅删 2 项", out.count("[已删]") == 2, out.count("[已删]"))

p = make_series("showH")
shutil.rmtree(p["bundle"])
rc, out = run_clean("showH", intermediates_only=True)
check("成品不存在仍返回 0", rc == 0, rc)
check("jycache 已删", not os.path.exists(p["jy"]))
check("workdir 已删", not os.path.exists(p["work"]))
check("草稿保留", os.path.exists(p["draft"]))
check("无成品相关行", "export_bundle" not in out, out)

p = make_series("showI")
rc, out = run_clean("showI", intermediates_only=True, include_drafts=True)
check("intermediates-only 压过 include-drafts：草稿保留", os.path.exists(p["draft"]))
check("成品保留", os.path.exists(p["bundle"]))

def make_multi(name, *, with_job=False):
    """造一部剧的两个版本：基础版 + `_b`，共享 __jycache__ / workdir。"""
    src = os.path.join(TMP, name, "系列源目录")
    os.makedirs(os.path.join(src, "cover_job"), exist_ok=True)
    jy = os.path.join(src, "__jycache__")
    os.makedirs(jy, exist_ok=True)
    with open(os.path.join(jy, "a.bin"), "wb") as f:
        f.write(b"x" * 4096)
    work = os.path.join(TMP, f"pipeline/_work_{name}_deadbeef")
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, "b.bin"), "wb") as f:
        f.write(b"y" * 8192)
    bundles = {}
    for suffix in ("", "_b"):
        dn = name + suffix
        bundle = os.path.join(TMP, "L", dn)
        make_bundle(bundle, dn)
        draft = os.path.join(TMP, "drafts", dn)
        os.makedirs(draft, exist_ok=True)
        sm.record(dn, source_dir=src, jycache_dir=jy, workdir=work,
                  export_file=os.path.join(bundle, f"{dn}.mp4"), draft_dir=draft)
        bundles["b" if suffix else "a"] = bundle
    if with_job:
        sys.path.insert(0, os.path.join(_ROOT, "lib"))
        import job_manifest as jm
        jd = os.path.join(src, "cover_job")
        for rel in jm.JOB_DIRS:
            os.makedirs(os.path.join(jd, *rel.split("/")), exist_ok=True)
        with open(os.path.join(jd, "01_input", "synopsis.txt"), "w", encoding="utf-8") as f:
            f.write("测试简介")
        job = jm.build_job(name)
        jm.save_job(job, jd)
        jm.update_job(jd, {"video": {
            "export_state": "exported",
            "outputs": {
                "a": {"state": "exported", "export_file": "A.mp4"},
                "b": {"state": "exported", "export_file": "B.mp4"},
            }}}, event="test_seed", detail="seed outputs")
    return {"src": src, "jy": jy, "work": work, "bundles": bundles,
            "drafts": {"a": os.path.join(TMP, "drafts", name),
                       "b": os.path.join(TMP, "drafts", name + "_b")}}


print("\n== ⑦ 默认整剧清：会删掉别的版本（回归重点） ==")
p = make_multi("multiA")
rc, out = run_clean("multiA")
check("返回 0", rc == 0, rc)
check("基础版成品已删", not os.path.exists(p["bundles"]["a"]))
check("b 版成品也已删（默认整剧）", not os.path.exists(p["bundles"]["b"]), out)
check("共享 jycache 已删", not os.path.exists(p["jy"]))
check("共享 workdir 已删", not os.path.exists(p["work"]))
check("输出声明整部剧", "整部剧" in out, out)

print("\n== ⑧ --profile b：只清 b，保留 a 与共享产物 ==")
p = make_multi("multiB")
rc, out = run_clean("multiB", profile="b")
check("返回 0", rc == 0, rc)
check("b 版成品已删", not os.path.exists(p["bundles"]["b"]))
check("a 版成品保留", os.path.exists(p["bundles"]["a"]), out)
check("共享 jycache 保留", os.path.exists(p["jy"]))
check("共享 workdir 保留", os.path.exists(p["work"]))
check("提示仍有版本引用", "仍有 1 个版本引用" in out, out)
check("不删草稿", os.path.exists(p["drafts"]["a"]) and os.path.exists(p["drafts"]["b"]))

print("\n== ⑨ --profile 与 --intermediates-only 互斥 ==")
p = make_multi("multiC")
rc, out = run_clean("multiC", profile="b", intermediates_only=True)
check("参数冲突返回 1", rc == 1, rc)
check("冲突时零删除", os.path.exists(p["bundles"]["a"]) and os.path.exists(p["bundles"]["b"])
      and os.path.exists(p["jy"]))
check("输出说明互斥", "不能与 --profile 同用" in out, out)
rc, out = run_clean("multiC", profile="z")
check("不存在的版本返回 1", rc == 1, rc)
check("提示现有版本", "现有:" in out and "a=" in out and "b=" in out, out)

print("\n== ⑩ 体积按 realpath 去重：共享中间产物只计一次 ==")
p = make_multi("multiD")
rc, out = run_clean("multiD", dry_run=True)
check("返回 0", rc == 0, rc)
check("jycache 只计划一次", out.count("[计划] jycache_dir") == 1, out)
check("workdir 只计划一次", out.count("[计划] workdir") == 1, out)
check("两个版本的成品都计划", out.count("[计划] export_bundle") == 2, out)
check("共享产物未被重复计数（合计只出现一次 jycache/work）",
      out.count("[计划] jycache_dir") == 1 and out.count("[计划] workdir") == 1, out)

print("\n== ⑪ shared_with：每个版本记下还被谁引用 ==")
p = make_multi("multiE")
ma = json.load(open(sm._manifest_path("multiE"), encoding="utf-8"))
mb = json.load(open(sm._manifest_path("multiE_b"), encoding="utf-8"))
check("基础版 shared_with 记 b", ma.get("shared_with", {}).get("jycache_dir") == ["multiE_b"],
      ma.get("shared_with"))
check("b 版 shared_with 记基础版", mb.get("shared_with", {}).get("workdir") == ["multiE"],
      mb.get("shared_with"))

print("\n== ⑫ 回写：单版本清只改该版本，全部清完才置整剧 cleaned ==")
p = make_multi("multiF", with_job=True)
rc, out = run_clean("multiF", profile="b")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("单版本清 rc=0", rc == 0, rc)
check("outputs.b.state=cleaned", job["video"]["outputs"]["b"]["state"] == "cleaned",
      job["video"]["outputs"])
check("outputs.a.state 仍 exported", job["video"]["outputs"]["a"]["state"] == "exported",
      job["video"]["outputs"])
check("顶层 export_state 仍 exported", job["video"].get("export_state") == "exported",
      job["video"].get("export_state"))
rc, out = run_clean("multiF")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("整剧清 rc=0", rc == 0, rc)
check("整剧清后 export_state=cleaned", job["video"].get("export_state") == "cleaned",
      job["video"].get("export_state"))
check("整剧清后两版本都 cleaned",
      {v["state"] for v in job["video"]["outputs"].values()} == {"cleaned"},
      job["video"]["outputs"])

def _bundle(path, name):
    make_bundle(path, name)
    return path


def _seed_outputs(src, name, outputs):
    sys.path.insert(0, os.path.join(_ROOT, "lib"))
    import job_manifest as jm
    jd = os.path.join(src, "cover_job")
    for rel in jm.JOB_DIRS:
        os.makedirs(os.path.join(jd, *rel.split("/")), exist_ok=True)
    with open(os.path.join(jd, "01_input", "synopsis.txt"), "w", encoding="utf-8") as f:
        f.write("测试简介")
    jm.save_job(jm.build_job(name), jd)
    jm.update_job(jd, {"video": {"export_state": "exported", "outputs": outputs}},
                  event="test_seed", detail="seed outputs")


def make_outputs_only(name, b_with_path=True, extra_c=False):
    """只有 A 有 manifest；B（可选 C）只存在于 job.json.video.outputs。"""
    src = os.path.join(TMP, name, "系列源目录")
    os.makedirs(os.path.join(src, "cover_job"), exist_ok=True)
    jy = os.path.join(src, "__jycache__")
    os.makedirs(jy, exist_ok=True)
    with open(os.path.join(jy, "a.bin"), "wb") as f:
        f.write(b"x" * 4096)
    work = os.path.join(TMP, f"pipeline/_work_{name}_deadbeef")
    os.makedirs(work, exist_ok=True)
    a_bundle = _bundle(os.path.join(TMP, "L", name), name)
    a_draft = os.path.join(TMP, "drafts", name)
    os.makedirs(a_draft, exist_ok=True)
    sm.record(name, source_dir=src, jycache_dir=jy, workdir=work,
              export_file=os.path.join(a_bundle, f"{name}.mp4"), draft_dir=a_draft)
    bname = name + "_b"
    b_bundle = _bundle(os.path.join(TMP, "L", bname), bname)
    b_draft = os.path.join(TMP, "drafts", bname)
    os.makedirs(b_draft, exist_ok=True)
    a_out = {"state": "exported", "draft": name, "export_dir": a_bundle,
             "export_file": os.path.join(a_bundle, f"{name}.mp4")}
    b_out = {"state": "exported", "draft": bname}
    if b_with_path:
        b_out.update({"export_dir": b_bundle, "export_file": os.path.join(b_bundle, f"{bname}.mp4")})
    outputs = {"a": a_out, "b": b_out}
    if extra_c:
        outputs["c"] = {"state": "exported"}
    _seed_outputs(src, name, outputs)
    return {"src": src, "jy": jy, "work": work,
            "bundles": {"a": a_bundle, "b": b_bundle}, "drafts": {"a": a_draft, "b": b_draft}}


print("\n== ⑬ 只有 A 有 manifest、B 只在 outputs：整剧清必须删 B ==")
p = make_outputs_only("outA")
rc, out = run_clean("outA")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("返回 0", rc == 0, rc)
check("A 成品已删", not os.path.exists(p["bundles"]["a"]))
check("B 成品已删（台账 outputs 兜底）", not os.path.exists(p["bundles"]["b"]), out)
check("计划含 2 个 export_bundle", out.count("export_bundle") >= 2, out)
check("B 标注台账来源", "job.json.video.outputs.b" in out, out)
check("outputs.a/b 都 cleaned",
      {job["video"]["outputs"][k]["state"] for k in ("a", "b")} == {"cleaned"},
      job["video"]["outputs"])
check("顶层 export_state=cleaned", job["video"].get("export_state") == "cleaned",
      job["video"].get("export_state"))
check("没有写入 None 版本", "None" not in job["video"]["outputs"], job["video"]["outputs"])

print("\n== ⑭ B 只在 outputs 但缺 export_file：不删、不误标 cleaned ==")
p = make_outputs_only("outB", b_with_path=False)
rc, out = run_clean("outB")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("返回 0", rc == 0, rc)
check("A 成品已删", not os.path.exists(p["bundles"]["a"]))
check("B 成品保留", os.path.exists(p["bundles"]["b"]), out)
check("outputs.b.state 仍 exported", job["video"]["outputs"]["b"]["state"] == "exported",
      job["video"]["outputs"])
check("顶层 export_state 仍 exported", job["video"].get("export_state") == "exported",
      job["video"].get("export_state"))

print("\n== ⑮ a/b 都在 outputs 且 future c 无路径：逐版本回写 ==")
p = make_outputs_only("outC", extra_c=True)
rc, out = run_clean("outC")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("返回 0", rc == 0, rc)
check("A/B 成品都已删", not os.path.exists(p["bundles"]["a"])
      and not os.path.exists(p["bundles"]["b"]), out)
check("a/b 标 cleaned", job["video"]["outputs"]["a"]["state"] == "cleaned"
      and job["video"]["outputs"]["b"]["state"] == "cleaned", job["video"]["outputs"])
check("c 未被误标 cleaned", job["video"]["outputs"]["c"]["state"] == "exported",
      job["video"]["outputs"])
check("顶层仍 exported（c 未清）", job["video"].get("export_state") == "exported",
      job["video"].get("export_state"))

print("\n== ⑯ 真实场景：只有 A manifest + outputs a/b，无任何 B manifest ==")
p = make_outputs_only("outD")
mans = sorted(f for f in os.listdir(sm.MANIFEST_DIR) if f.startswith("outD"))
check("只有 A 一条 manifest", mans == ["outD.json"], mans)
rc, out = run_clean("outD", dry_run=True)
check("dry-run 返回 0", rc == 0, rc)
check("dry-run 计划含 2 个 export_bundle", out.count("[计划] export_bundle") == 2, out)
check("计划含 jycache_dir", "[计划] jycache_dir" in out, out)
check("计划含 workdir", "[计划] workdir" in out, out)
check("B 由台账 outputs 纳入", "video.outputs.b 纳入清理" in out, out)
check("dry-run 未删 A", os.path.exists(p["bundles"]["a"]))
check("dry-run 未删 B", os.path.exists(p["bundles"]["b"]))
rc, out = run_clean("outD")
job = json.load(open(os.path.join(p["src"], "cover_job", "job.json"), encoding="utf-8"))
check("真删返回 0", rc == 0, rc)
check("A/B 成品都已删", not os.path.exists(p["bundles"]["a"])
      and not os.path.exists(p["bundles"]["b"]), out)
check("outputs.a/b 均 cleaned",
      {job["video"]["outputs"][k]["state"] for k in ("a", "b")} == {"cleaned"},
      job["video"]["outputs"])
check("顶层 export_state=cleaned", job["video"].get("export_state") == "cleaned",
      job["video"].get("export_state"))

print("\n== ⑰ 封面缺件不再阻断；导出未完成（缺 mp4 / progress 未完成）必须中止 ==")
# 语义（pipeline/manual_clean.py:513-519 注释 + lib/export_bundle.audit_bundle）：
#   阻断项只有「导出没成功」＝mp4 非空 + progress.done；封面只作发布质量提示，
#   不进 missing（cover_notes），所以缺封面既不中止也不进告警。
p = make_series("showJ", with_receipt=True)
os.remove(os.path.join(p["bundle"], "showJ-封面.jpg"))
rc, out = run_clean("showJ", dry_run=True)
check("缺封面 dry-run 不中止（rc=0）", rc == 0, rc)
check("缺封面 dry-run 不进成品告警", "[告警] 成品产物校验未通过" not in out, out)
check("缺封面 dry-run 计划照常输出", "[计划] export_bundle" in out, out)
check("缺封面 dry-run 成品仍在", os.path.exists(p["bundle"]))
rc, out = run_clean("showJ", require_receipts=True)
check("缺封面严格模式不中止（rc=0）", rc == 0, rc)
check("缺封面严格模式回执照常通过", "[通过] 回执校验" in out, out)
check("缺封面按当前策略清理（成品目录已删）", not os.path.exists(p["bundle"]), out)

p = make_series("showK", with_receipt=True)
os.remove(os.path.join(p["bundle"], "showK.mp4"))
rc, out = run_clean("showK", dry_run=True)
check("缺 mp4 dry-run 降级为告警（rc=0）", rc == 0, rc)
check("dry-run 告警文案与实现一致",
      "[告警] 成品产物校验未通过（dry-run 仅提示，计划照常输出）" in out, out)
check("告警列出真实缺件（mp4 缺失）", "mp4 缺失" in out, out)
check("缺 mp4 dry-run 未删成品", os.path.exists(p["bundle"]))
rc, out = run_clean("showK", require_receipts=True)
check("回执在但缺 mp4 → 中止（rc=1）", rc == 1, rc)
check("失败分类为台账与磁盘不一致", "[冲突] 台账与磁盘不一致" in out, out)
check("缺 mp4 成品目录保留", os.path.exists(p["bundle"]))

p = make_series("showL")
with open(os.path.join(p["bundle"], "showL.mp4.progress.json"), "w", encoding="utf-8") as f:
    json.dump({"progress": 60, "done": False}, f)
rc, out = run_clean("showL")
check("progress 未完成 → 中止（rc=1）", rc == 1, rc)
check("progress 未完成分类为成品产物校验未通过",
      "[冲突] 成品产物校验未通过" in out, out)
check("缺件说明含 progress.done", "progress.json done != true" in out, out)
check("progress 未完成成品目录保留", os.path.exists(p["bundle"]))

print("\n" + ("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}"))
sys.exit(1 if fails else 0)
