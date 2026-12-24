"""验证初期网页数据质量筛选：低质过滤、防误杀保护、去重与回放一致性。"""

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ccnu_app.selection.filter as cli
from ccnu_app.cli import main
from ccnu_app.config import TEMPLATE
from ccnu_app.selection import intake, quality
from ccnu_app.topics import snapshot as snapshots


def _doc(url, title, body, *, source="测试单位", published="2026-11-20"):
    return {"url": url, "title": title, "body": body, "source": source, "published": published}


class IntakeTests(unittest.TestCase):
    """通用初筛直接检查冻结正文的可引用信息，复核抽样和回放只需要快照与运行清单。"""

    def test_intake_retains_short_standalone_facts_without_a_topic(self):
        fact = "兹定于2026年11月24日下午召开学院教职工大会，地点是二楼报告厅，请全院教职工参加。"
        title = "学院教职工大会通知"
        incomplete = "第六条 学生应当根据相关规定提交对应材料，具体办理材料和格式见附件。"
        bodies = [fact, "https://example.org/original", f"{title}\n上一篇：校园新闻\n下一篇：没有了", incomplete]
        rows = [dict(url=f"https://example.org/{index}", title=title, body=body,
                     source="学院", published="2026-11-24") for index, body in enumerate(bodies)]
        results = intake.assess(rows)
        self.assertEqual(["可引用片段候选", "来源页", "回查原页", "单项证据待核"], [row["status"] for row in results])
        evidence = results[0]["facts"]["带时点的具体安排"]
        self.assertEqual(fact[evidence["start"]:evidence["end"]], evidence["quote"])
        self.assertTrue(results[-1]["facts"]["明确条款"]["requires_context"])
        self.assertEqual([results[0]], intake.priority_sample(results, 3, 20261124))

    def test_screen_command_replays_without_a_question_set(self):
        # 走真实命令入口并在临时目录生成快照，确保无题库时仍可复现复核样本。
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            row = _doc("https://example.org/1", "学院教职工大会通知",
                       "兹定于2026年11月24日下午召开学院教职工大会，地点是二楼报告厅，请全院教职工参加。")
            data = root / "documents.jsonl.gz"
            with gzip.open(data, "wt", encoding="utf-8") as output:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
            snapshots.write_json(root / "snapshot.json", {
                "schema_version": 1, "document_count": 1, "documents_sha256": snapshots.sha256_file(data),
            })
            cmd = ["--config", str(TEMPLATE), "admin", "screen"]
            first, replay = root / "first", root / "replay"
            self.assertEqual(0, main([*cmd, "--snapshot", str(root), "--out", str(first)]))
            self.assertEqual(0, main([*cmd, "--replay", str(first), "--out", str(replay)]))
            self.assertEqual(1, json.loads((first / "run.json").read_text("utf-8"))["review_pages"])
            for name in ("triage.csv", "review.jsonl", "review.md"):
                self.assertEqual((first / name).read_bytes(), (replay / name).read_bytes())


class QualityFilterTests(unittest.TestCase):
    def test_archive_recovery_keeps_existing_duplicate_representative(self):
        body = "教务处公布期末考试工作安排。各教学单位负责提前协调考场、监考人员与学生通知，具体时间以学校排考结果为准。"
        existing = _doc("https://edu.ccnu.edu.cn/info/1001/1001.htm", "期末考试安排", body)
        recovered = _doc("https://edu.ccnu.edu.cn/info/1001/1.htm", "期末考试安排", body)
        result = quality.assess_quality([existing, recovered], {recovered["url"]: {"archived_article": True}})
        self.assertIn(result[0]["decision"], quality.KEPT_STATUSES)
        self.assertEqual(existing["url"], result[1]["canonical_url"])

    def test_short_facts_are_searchable_but_attachment_names_and_shells_are_filtered(self):
        origin = "https://lib.ccnu.edu.cn/info/1001/"
        rows = [
            _doc(origin + "1001.htm", "图书馆开放安排", "图书馆本周五闭馆。"),
            _doc(origin + "1002.htm", "活动改期通知", "改至周五。详见附件。"),
            _doc(origin + "1003.htm", "材料下载通知", "详见附件。"),
            _doc(origin + "1004.htm", "活动改期通知", "改至周五.pdf"),
        ]
        context = {row["url"]: {"att_total": 1, "att_names": ["改至周五.pdf"] if idx == 3 else ["材料.pdf"]}
                   for idx, row in enumerate(rows) if idx}
        decisions = quality.assess_quality(rows, context, as_of="2026-11-26")
        self.assertEqual([quality.KEEP_NEEDS_CLEANUP, quality.KEEP_NEEDS_CLEANUP,
                          quality.DROP_ATTACHMENT_STUB, quality.DROP_ATTACHMENT_STUB],
                         [item["decision"] for item in decisions])

    def test_drops_all_confirmed_low_quality_categories(self):
        rows = [
            _doc("https://career.ccnu.edu.cn/news/view/aid/1/tag/tzgg", "出国留学需要注意哪些事项",
                 "出国留学需要注意哪些事项\n收藏\n浏览：409次 分享至：\n发布时间：2026年01月23日 来源：才立方演示平台\n上一篇：甲\n下一篇：没有了"),
            _doc("https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=1", "仪器采购认定表",
                 "仪器采购认定表 [关闭此页] 请输入四位验证码： 再次下载请刷新页面"),
            _doc("https://art.ccnu.edu.cn/info/1195/3156.htm", "测试",
                 "测试" * 25),
            _doc("https://ling.ccnu.edu.cn/info/1047/1862.htm", "无锡制售假羊肉案嫌犯否认用老鼠肉做原料",
                 "无锡制售假羊肉案嫌犯否认用老鼠肉做原料" * 8),
            _doc("https://faculty.ccnu.edu.cn/tianyuan1/en/index.htm", "华中师范大学教师主页 田元 Home Home",
                 "Personal Profile\nNo Content\n" + "a1b2c3d4" * 20),
            _doc("https://qlpl.ccnu.edu.cn/info/1250/1504.htm",
                 'IOPP Forum：赵杰, "Search for CME", Room 9409, 2019.2.28',
                 'IOPP Forum：赵杰, "Search for CME", Room 9409, 2019.2.28'),
            _doc("https://bwc.ccnu.edu.cn/info/1007/2047.htm", "交通通知",
                 "https://mp.weixin.qq.com/s/gkIWTe_Xw4dCLUZn0n-4gg"),
            _doc("https://jc.ccnu.edu.cn/info/1077/2204.htm", "廉政宣传月通知",
                 "具体点击链接：http://jwjcc.ccnu.edu.cn/info/1011/2656.htm"),
            _doc("https://cwc.ccnu.edu.cn/info/1049/6632.htm", "2024学年收费目录清单",
                 ("如果您无法在线浏览此 PDF 文件，则可以\n下载免费小巧的 福昕(Foxit) PDF 阅读器,安装后即可在线浏览 或\n下载免费的 Adobe Reader PDF 阅读器,安装后即可在线浏览\n") * 3),
            _doc("https://ec-vlab.ccnu.edu.cn/info/1029/1064.htm", "国内设备采购合同范本(2019新)",
                 "国内设备采购合同范本(2019新)\n附件【国内设备采购合同范本(2019新).doc】已下载次"),
            _doc("https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=2", "政府采购供应商质疑函范本",
                 "政府采购供应商质疑函范本\n发布时间：2018-06-08 16:00:19\n[打印此页] [关闭此页]\n附件：政府采购供应商质疑函范本\n2018年06月08日"),
            _doc("https://vlab.ccnu.edu.cn/hpzy/", "华中师范大学",
                 "实验项目一\n实验项目二\n实验项目三\n实验项目四"),
            _doc("https://ling.ccnu.edu.cn/info/1054/1892.htm", "当代中国语言生活中的问题",
                 "篇名：当代中国语言生活中的问题\n作者：李宇明\n来源：《中国社会科学》2012年第9期"),
            _doc("https://archives.ccnu.edu.cn/info/1048/1634.htm", "PDF阅读器AdbeRdr70",
                 "阅读PDF格式文件的必备阅读器，Adobe Acrobat Reader 是一个查看、阅读和打印PDF文件的最佳工具。"),
            _doc("https://jc.ccnu.edu.cn/info/1136/2732.htm", "武汉摄影实践第四日作品",
                 "摄影：陈雨晴 摄影：李佳仪 摄影：余典 摄影：占泺涵 摄影：杨莘淞"),
            _doc("https://houqin.ccnu.edu.cn/info/1014/8213.htm", "物业防疫消杀突击队在行动（二）",
                 "物业防疫消杀突击队在行动（二）\n作者：李虎 发布时间 : 2020年03月13日 20:42 阅读：次\n下一条：物业防疫消杀突击队在行动（三）\n上一条：物业防疫消杀突击队在行动（一）"),
        ]
        ctx = {
            "https://ec-vlab.ccnu.edu.cn/info/1029/1064.htm": {
                "att_total": 1, "att_readable": 0, "att_missing": 1, "att_needs_ocr": 0,
                "att_names": ["国内设备采购合同范本(2019新).doc"],
            },
            "https://houqin.ccnu.edu.cn/info/1014/8213.htm": {
                "att_total": 0, "att_readable": 0, "att_missing": 0, "att_needs_ocr": 0,
                "att_names": [], "html_img_count": 6, "html_has_video": False,
                "html_has_iframe_pdf": False, "html_has_table": False,
            },
        }
        decisions = {d["url"]: d for d in quality.assess_quality(rows, ctx)}
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://career.ccnu.edu.cn/news/view/aid/1/tag/tzgg"]["decision"])
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=1"]["decision"])
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://art.ccnu.edu.cn/info/1195/3156.htm"]["decision"])
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://ling.ccnu.edu.cn/info/1047/1862.htm"]["decision"])
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://faculty.ccnu.edu.cn/tianyuan1/en/index.htm"]["decision"])
        self.assertEqual(quality.DROP_INVALID_SHELL, decisions["https://qlpl.ccnu.edu.cn/info/1250/1504.htm"]["decision"])
        self.assertEqual(quality.DROP_LINK_ONLY, decisions["https://bwc.ccnu.edu.cn/info/1007/2047.htm"]["decision"])
        self.assertEqual(quality.DROP_LINK_ONLY, decisions["https://jc.ccnu.edu.cn/info/1077/2204.htm"]["decision"])
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://cwc.ccnu.edu.cn/info/1049/6632.htm"]["decision"])
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://ec-vlab.ccnu.edu.cn/info/1029/1064.htm"]["decision"])
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=2"]["decision"])
        self.assertEqual(quality.DROP_INDEX_OR_BIB, decisions["https://vlab.ccnu.edu.cn/hpzy/"]["decision"])
        self.assertEqual(quality.DROP_INDEX_OR_BIB, decisions["https://ling.ccnu.edu.cn/info/1054/1892.htm"]["decision"])
        self.assertEqual(quality.DROP_INDEX_OR_BIB, decisions["https://archives.ccnu.edu.cn/info/1048/1634.htm"]["decision"])
        self.assertEqual(quality.DROP_MEDIA_STUB, decisions["https://jc.ccnu.edu.cn/info/1136/2732.htm"]["decision"])
        self.assertEqual(quality.DROP_MEDIA_STUB, decisions["https://houqin.ccnu.edu.cn/info/1014/8213.htm"]["decision"])

    def test_preserves_valid_short_pages_fixable_pages_and_isolates_publicity(self):
        rows = [
            # 有效短通知（不误杀）
            _doc("https://bio.ccnu.edu.cn/info/1220/9558.htm", "教职工大会通知",
                 "兹定于2021年2月28日（本周日）下午2：00在5301报告厅召开全院教职工大会，会议内容重要，请各位老师准时参会！\n生命科学学院"),
            # 有效联系方式短页（不误杀）
            _doc("https://law.ccnu.edu.cn/contact.htm", "联系我们",
                 "电话：027-67866130\n地址：武汉市珞喻路152号华中师范大学法学院\n邮编：430079", published=""),
            # 正文含有效操作说明 + 尾部 Foxit 提示（应保留并标修复，不误杀）
            _doc("https://chem.ccnu.edu.cn/info/1082/16811.htm", "创新项目报名通知",
                 "请院内有意向报名的项目，填写附件1/2/3/4，电子版于3月23日11:00前发送至邮箱demo@ccnu.edu.cn，纸质版交至化学楼302室马老师处。\n"
                 "如果您无法在线浏览此 PDF 文件，则可以 下载免费小巧的 福昕(Foxit) PDF 阅读器,安装后即可在线浏览"),
            # 泛化站名标题但正文充实（应保留并标 GENERIC_OR_BAD_TITLE）
            _doc("https://jjh.ccnu.edu.cn/article/21/preview", "华中师范大学教育发展基金会",
                 "第一章 总则 第一条 本单位的名称是华中师范大学教育发展基金会。第二条 本基金会属于非公募基金会，系慈善组织，从事公益性、非营利性活动。",
                 source="教育发展基金会", published=""),
            # 科技处疑似错日（应保留并标 DATE_MISSING_OR_SUSPECT）
            _doc("https://kjc.ccnu.edu.cn/info/1008/1644.htm", "项目申报通知",
                 "校内各相关单位：根据国家自然科学基金委员会年度项目指南要求，现组织开展我校年度面上项目和青年科学基金项目申报工作，请于规定截止时间前完成系统填报。",
                 published="2026-09-01"),
            # 校园网使用指南（完全干净有效页）
            _doc("https://art.ccnu.edu.cn/info/1195/13287.htm", "校园网使用指南",
                 "校园网有线与无线均需使用统一身份认证账号密码登录，一次认证长期有效。忘记密码可直接访问 https://one.ccnu.edu.cn 重置，如遇网络故障请联系信息办服务热线 027-67865326。"),
            # 个人拟录取名单公示（应归入保留-名单公示待隔离）
            _doc("https://foaie.ccnu.edu.cn/info/1022/13713.htm", "人工智能教育学部2026年博士招生补录信息公示",
                 "经学部招生工作领导小组研究决定，拟补录6位考生，现将考生信息公示如下：考生编号 姓名 报考专业 拟录取意见 105116111392622 张某 教育技术学 拟录取。"),
            # 正常英文师资简介（不得因 26 字母多样性低被误判为灌水）
            _doc("https://sfl.ccnu.edu.cn/info/1127/17491.htm", "戴德睿·奥斯本",
                 "Prof. Deirdre Osborne is a Distinguished Professor in Literatures and Drama in English, Honorary Research Fellow, "
                 "specializing in contemporary British theatre, postcolonial writing, and literary pedagogy across international universities "
                 "with numerous monographs and peer-reviewed articles published in leading academic journals."),
            # 短学术讲座通知（含时间/地点/报告人，无媒体署名，不得误杀）
            _doc("https://qlpl.ccnu.edu.cn/info/1250/1693.htm", "空间、几何、力",
                 "时间：3月4日星期五下午2：30\n地点：9409会议室\n报告人：蔡勖\n报告题目：空间、几何、力"),
            # 正常【...】编者按/说明段落不得被误当成 VSB 附件行剥离
            _doc("https://politics.ccnu.edu.cn/info/1347/10572.htm", "学术动态|《团结报》发表理论文章",
                 "作者：张艳国教授\n【《团结报》创刊于1956年，是我国八个民主党派唯一的中央级报纸，本次整版刊发我校教授关于统一战线理论研究的重要文章。】"),
            # 含空格外文 PDF 文件名 + 电脑端 PDF 提示（应归入附件承载壳）
            _doc("https://dge.ccnu.edu.cn/info/2021/33731.htm", "2026年国际学生招生指南（印尼语版本）",
                 "PENERIMAAN TAHUN 2026 UNTUK MAHASISWA INTERNASIONAL（印尼语）.pdf\n【PENERIMAAN TAHUN 2026 UNTUK MAHASISWA INTERNASIONAL（印尼语）.pdf】已下载次"),
            _doc("https://ling.ccnu.edu.cn/info/1043/4443.htm", "语言研究所2019年调剂公告",
                 "（注意：此页面内容为pdf格式，如果内容无法显示，请您在电脑端查看！）\n如果您无法在线浏览此 PDF 文件，则可以 下载免费小巧的 福昕(Foxit) PDF 阅读器,安装后即可在线浏览"),
        ]
        ctx = {
            "https://dge.ccnu.edu.cn/info/2021/33731.htm": {
                "att_total": 1, "att_readable": 0, "att_missing": 1, "att_needs_ocr": 0, "att_names": [],
            },
            # 即使 HTML 中存在布局 table，zb 附件占位壳仍应被识别过滤
            "https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=4067898": {
                "att_total": 0, "att_readable": 0, "att_missing": 0, "att_needs_ocr": 0, "att_names": [],
                "html_img_count": 0, "html_has_video": False, "html_has_iframe_pdf": False, "html_has_table": True,
            },
        }
        rows.append(_doc("https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=4067898", "华中师范大学采购工作手册",
                         "华中师范大学采购工作手册\n发布时间：2024-05-27 19:32:22\n[打印此页] [关闭此页]\n附件：华师采购工作手册\n2024年05月27日"))
        decisions = {d["url"]: d for d in quality.assess_quality(rows, ctx)}
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://bio.ccnu.edu.cn/info/1220/9558.htm"]["decision"])
        self.assertEqual(quality.KEEP_NEEDS_CLEANUP, decisions["https://law.ccnu.edu.cn/contact.htm"]["decision"])
        self.assertIn("SHORT_BODY_REVIEW", decisions["https://law.ccnu.edu.cn/contact.htm"]["quality_flags"])
        self.assertEqual(quality.KEEP_NEEDS_CLEANUP, decisions["https://chem.ccnu.edu.cn/info/1082/16811.htm"]["decision"])
        self.assertIn("BOILERPLATE_IN_BODY", decisions["https://chem.ccnu.edu.cn/info/1082/16811.htm"]["quality_flags"])
        self.assertEqual(quality.KEEP_NEEDS_CLEANUP, decisions["https://jjh.ccnu.edu.cn/article/21/preview"]["decision"])
        self.assertIn("GENERIC_OR_BAD_TITLE", decisions["https://jjh.ccnu.edu.cn/article/21/preview"]["quality_flags"])
        self.assertIn("DATE_MISSING_OR_SUSPECT", decisions["https://kjc.ccnu.edu.cn/info/1008/1644.htm"]["quality_flags"])
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://art.ccnu.edu.cn/info/1195/13287.htm"]["decision"])
        self.assertEqual(quality.KEEP_INDIVIDUAL_REVIEW, decisions["https://foaie.ccnu.edu.cn/info/1022/13713.htm"]["decision"])
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://sfl.ccnu.edu.cn/info/1127/17491.htm"]["decision"])
        self.assertEqual(quality.KEEP_NEEDS_CLEANUP, decisions["https://qlpl.ccnu.edu.cn/info/1250/1693.htm"]["decision"])
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://politics.ccnu.edu.cn/info/1347/10572.htm"]["decision"])
        self.assertGreaterEqual(decisions["https://politics.ccnu.edu.cn/info/1347/10572.htm"]["cleaned_chars"], 60)
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://dge.ccnu.edu.cn/info/2021/33731.htm"]["decision"])
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://ling.ccnu.edu.cn/info/1043/4443.htm"]["decision"])
        self.assertEqual(quality.DROP_ATTACHMENT_STUB, decisions["https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=4067898"]["decision"])

    def test_post_cleaning_exact_dedup_keeps_authoritative_canonical(self):
        core = "为规范我校本科生学籍管理工作，保障学生合法权益，根据教育部普通高等学校学生管理规定，特制定本实施细则并自公布之日起执行。"
        rows = [
            _doc("https://houqin.ccnu.edu.cn/info/1014/9999.htm", "关于印发学籍管理细则的通知",
                 f"关于印发学籍管理细则的通知\n作者：编辑 发布时间 : 2025年05月01日 10:00 阅读：次\n{core}\n上一条：甲\n下一条：乙"),
            _doc("https://www.ccnu.edu.cn/info/1075/1001.htm", "关于印发学籍管理细则的通知", core),
            # 同正文但附件不同的另一通知不应合并去重
            _doc("https://chem.ccnu.edu.cn/info/1108/2001.htm", "关于印发学籍管理细则的通知", core),
        ]
        ctx = {
            "https://chem.ccnu.edu.cn/info/1108/2001.htm": {
                "att_total": 1, "att_readable": 1, "att_missing": 0, "att_needs_ocr": 0,
                "att_names": ["化学学院补充附件.pdf"],
            }
        }
        decisions = {d["url"]: d for d in quality.assess_quality(rows, ctx)}
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://www.ccnu.edu.cn/info/1075/1001.htm"]["decision"])
        self.assertEqual(quality.DROP_EXACT_DUPLICATE, decisions["https://houqin.ccnu.edu.cn/info/1014/9999.htm"]["decision"])
        self.assertEqual("https://www.ccnu.edu.cn/info/1075/1001.htm",
                         decisions["https://houqin.ccnu.edu.cn/info/1014/9999.htm"]["canonical_url"])
        self.assertEqual(quality.KEEP_CLEAN, decisions["https://chem.ccnu.edu.cn/info/1108/2001.htm"]["decision"])

    def test_cli_exports_readable_kept_snapshot_and_replays_identically(self):
        rows = [
            _doc("https://a.ccnu.edu.cn/1.htm", "办事指南",
                 "学生办理校园卡补办业务需携带本人有效身份证件前往一站式服务大厅一楼自助终端或人工窗口办理，现场立等可取。"),
            _doc("https://b.ccnu.edu.cn/2.htm", "跳转页", "https://example.org/redirect"),
            _doc("https://c.ccnu.edu.cn/3.htm", "2026年拟录取名单公示",
                 "经学院研究生招生工作领导小组审核通过，现将2026年硕士研究生拟录取名单予以公示，公示期为十个工作日，如有异议请实名反映。"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snap"
            snap_dir.mkdir()
            gz = snap_dir / "documents.jsonl.gz"
            with gz.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed:
                for row in sorted(rows, key=lambda r: r["url"]):
                    packed.write((json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
            snapshots.write_json(snap_dir / "snapshot.json", {
                "schema_version": 1,
                "document_count": len(rows),
                "documents_sha256": snapshots.sha256_file(gz),
            })

            out1 = root / "run1"
            cli.run(snap_dir, out1, exclude_individual=True, clean_text=True)
            _, kept_rows = snapshots.read_snapshot(out1 / "kept_snapshot")
            self.assertEqual(["https://a.ccnu.edu.cn/1.htm"], [r["url"] for r in kept_rows])

            out2 = root / "run2"
            original = json.loads((out1 / "run.json").read_text(encoding="utf-8"))
            cli.run(snap_dir, out2, exclude_individual=original["exclude_individual"],
                    clean_text=original["cleaned_body_applied"], expected=original)
            replay_manifest = json.loads((out2 / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(original["output_sha256"], replay_manifest["output_sha256"])


if __name__ == "__main__":
    unittest.main()
