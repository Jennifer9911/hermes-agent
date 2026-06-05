import hashlib
import json

from gateway.image2_prompt import compile_image2_prompt_payload
from gateway.image2_print import package_flat_print_outputs, parse_print_spec, pixels_for_mm, reconcile_print_spec_to_approved_orientation
from gateway.image2_print_visual_gate import evaluate_print_visual_gate
from gateway.image2_store import Image2JobStore
from PIL import Image, ImageDraw
from types import SimpleNamespace


def test_grouped_menu_lightbox_uses_surrounding_context_rules():
    payload = {
        "source_platform": "feishu",
        "text": "帮我设计火宫殿多张菜牌一起展示的菜单灯箱，包含剁椒鱼头和辣椒小炒肉，要看周边菜牌系列关系",
    }

    compiled = compile_image2_prompt_payload(payload)
    summary = compiled["visual_brief_summary"]
    prompt = compiled["one_shot_design_prompt"]

    assert summary["placement_context"] == "grouped"
    assert summary["style_family"] == "combo-poster"
    assert "多菜组合呈现" in prompt
    assert "周边菜牌系列关系" in prompt
    assert "直接调用图片生成工具生成一张完整图片" in prompt


def test_dish_realism_rules_prevent_ai_invented_portions():
    payload = {
        "source_platform": "feishu",
        "text": "帮我做一个排骨藕汤单品海报，30×45cm，单独灯箱展示",
    }

    compiled = compile_image2_prompt_payload(payload)
    prompt = compiled["one_shot_design_prompt"]

    assert "菜品出品真实性硬约束" in prompt
    assert "门店标准、门店随手实拍或过往同类菜品照片" in prompt
    assert "排骨块数、藕片数量和汤汁高度必须按参考/门店标准" in prompt
    assert "不得为显得丰盛自行加量" in prompt


def test_negative_change_constraint_does_not_trigger_source_edit_mode():
    payload = {
        "source_platform": "feishu",
        "text": "Codex链路验证：请生成火宫殿排骨藕汤单品海报，单独主展示，绿色轻爽风格；不要凭空改变排骨块数、藕片数量、碗盘大小、汤汁高度",
    }

    compiled = compile_image2_prompt_payload(payload)
    summary = compiled["visual_brief_summary"]
    prompt = compiled["one_shot_design_prompt"]

    assert summary["source_edit_mode"] is False
    assert summary["chatgpt_continuation_mode"] is False
    assert "基于用户引用图片进行 Image2 完整海报精修" not in prompt
    assert "参考源文件：无" not in prompt
    assert "直接调用图片生成工具生成一张完整图片" in prompt


def test_standalone_main_display_beats_store_standard_wording():
    payload = {
        "source_platform": "feishu",
        "text": "请生成一张火宫殿排骨藕汤单品海报，单独主展示，绿色轻爽风格；排骨块数、藕片数量、碗盘大小、汤汁高度按门店标准或参考照片，不自行加量",
    }

    compiled = compile_image2_prompt_payload(payload)
    summary = compiled["visual_brief_summary"]

    assert summary["placement_context"] == "standalone"
    assert summary["style_family"] == "green-fresh"
    assert summary["main_visual_object"] == "排骨藕汤"


def test_correction_request_locks_huixiang_pork_subject():
    payload = {
        "source_platform": "feishu",
        "text": "你是修改成绿色了，但是不是我要的菜品名称和菜品图片，重新生成下茴香猪肉绿色版本设计",
    }

    compiled = compile_image2_prompt_payload(payload)
    summary = compiled["visual_brief_summary"]
    prompt = compiled["one_shot_design_prompt"]

    assert summary["main_visual_object"] == "茴香猪肉"
    assert "名称和菜品图片" not in summary["main_visual_object"]
    assert "主视觉对象：茴香猪肉" in prompt


def test_image2_store_schema_supports_source_files_json_on_fresh_db(tmp_path):
    store = Image2JobStore(db_path=tmp_path / "image2.sqlite", runtime_root=tmp_path / "runtime")
    job = store.enqueue_feishu(
        {
            "source_platform": "feishu",
            "feishu_message_id": "om_test",
            "chat_id": "oc_test",
            "root_id": "om_test",
            "thread_id": "om_test",
            "text": "帮我设计火宫殿臭豆腐单品海报，单独灯箱展示",
            "source_files": [],
        }
    )

    assert job["status"] == "enqueued"
    assert job["task_id"].startswith("img2_")


def test_image2_store_persists_source_manifest_for_edit_tasks(tmp_path):
    source_path = tmp_path / "source.png"
    source_path.write_bytes(b"not-a-real-png-but-good-enough-for-manifest")
    store = Image2JobStore(db_path=tmp_path / "image2.sqlite", runtime_root=tmp_path / "runtime")
    job = store.enqueue_feishu(
        {
            "task_id": "img2_manifest_edit",
            "source_platform": "feishu",
            "feishu_message_id": "om_edit",
            "chat_id": "oc_test",
            "root_id": "om_edit",
            "thread_id": "om_edit",
            "text": "修改这张图：主标题放大一点，菜品不要换",
            "source_files": [{"path": str(source_path), "mime_type": "image/png"}],
        }
    )

    manifest = tmp_path / "runtime" / "img2_manifest_edit" / "source_manifest.json"

    assert job["status"] == "enqueued"
    assert manifest.read_text(encoding="utf-8")
    assert str(source_path) in manifest.read_text(encoding="utf-8")


def test_source_edit_preserves_source_aspect_when_user_does_not_specify_size(tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (1024, 1536), "white").save(source_path)

    compiled = compile_image2_prompt_payload(
        {
            "source_platform": "feishu",
            "text": "修改这张图：主标题稍微缩小一点，菜品不要换，仍然是排骨藕汤",
            "source_files": [{"path": str(source_path), "mime_type": "image/png"}],
        }
    )
    summary = compiled["visual_brief_summary"]
    brief = compiled["brief"]
    prompt = compiled["one_shot_design_prompt"]

    assert summary["source_edit_mode"] is True
    assert brief["constraints"]["aspect_ratio"] == "2:3"
    assert "比例 2:3" in prompt


def test_brush_calligraphy_request_is_a_hard_title_constraint_for_edits(tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (900, 1350), "white").save(source_path)

    compiled = compile_image2_prompt_payload(
        {
            "source_platform": "feishu",
            "text": "修改这张图：主标题用毛笔字，文字排版好看点，仍然是毛血旺",
            "source_files": [{"path": str(source_path), "mime_type": "image/png"}],
        }
    )
    prompt = compiled["one_shot_design_prompt"]
    summary = compiled["visual_brief_summary"]

    assert summary["source_edit_mode"] is True
    assert "无版权毛笔字/书法字形" in prompt
    assert "宋体" in prompt
    assert "不得使用宋体" in prompt
    assert "机械字体观感" in prompt


def test_all_poster_designs_default_to_brush_title_style():
    compiled = compile_image2_prompt_payload(
        {
            "source_platform": "feishu",
            "text": "设计一个火宫殿 T3 主KV海报，30*60cm，绿色海报风格",
        }
    )
    prompt = compiled["one_shot_design_prompt"]

    assert "所有海报一级标题默认使用无版权毛笔字/书法字形" in prompt
    assert "页脚、卖点、辅助信息必须跟随一级标题的字形气质" in prompt
    assert "不得使用宋体" in prompt


def test_feishu_image_message_type_can_trigger_image2_visual_request():
    import gateway.image2_feishu_ingress as ingress

    assert ingress.should_handle_feishu_visual_request(
        platform="feishu",
        text="帮我把这张图优化下，走图生图",
        message_type="image",
    )


def test_feishu_menu_combo_design_wording_triggers_image2_visual_request():
    import gateway.image2_feishu_ingress as ingress

    assert ingress.should_handle_feishu_visual_request(
        platform="feishu",
        text="帮我设计个套餐图，把这个套餐内容重新改下，绿色风格，40*60cm；\n[Image]",
        message_type="text",
    )


def test_feishu_text_post_with_image_attachment_is_image2_source_media(tmp_path):
    import gateway.image2_feishu_ingress as ingress

    source_path = tmp_path / "combo.png"
    Image.new("RGB", (900, 1350), "white").save(source_path)
    event = SimpleNamespace(
        text="帮我设计个套餐图，把这个套餐内容重新改下，绿色风格，40\\*60cm；\n[Image]",
        message_type="text",
        media_urls=[str(source_path)],
        media_types=["image/png"],
    )

    assert ingress.has_feishu_image2_source_media(event)


def test_feishu_image_message_enqueues_source_files_for_cdp(monkeypatch, tmp_path):
    import gateway.image2_feishu_ingress as ingress

    settings = ingress.Image2IngressSettings(
        enabled=True,
        db_path=tmp_path / "image2.sqlite",
        runtime_root=tmp_path / "runtime",
        launch_worker=False,
    )
    source_path = tmp_path / "source.png"
    Image.new("RGB", (900, 1350), "white").save(source_path)
    event = SimpleNamespace(
        text="帮我把这张图优化下，主标题用毛笔字",
        message_id="om_img_edit",
        message_type="image",
        media_urls=[str(source_path)],
        media_types=["image/png"],
        source=SimpleNamespace(
            platform=SimpleNamespace(value="feishu"),
            chat_id="oc_test",
            root_id="om_img_edit",
            thread_id="om_img_edit",
        ),
    )
    captured = {}

    def enqueue(_settings, payload):
        captured.update(payload)
        return {"task_id": "img2_image_edit"}

    ack = ingress.handle_image2_feishu_ingress_event(
        event,
        settings=settings,
        enqueue_func=enqueue,
    )

    assert "img2_image_edit" in str(ack)
    assert captured["source_files"]
    assert captured["source_files"][0]["path"] == str(source_path)
    assert captured["source_files"][0]["source"] == "feishu_direct_media"


def test_maoxuewang_subject_is_extracted_for_wiki_rule_smoke():
    compiled = compile_image2_prompt_payload(
        {
            "source_platform": "feishu",
            "text": "设计一个火宫殿T3测试海报：招牌毛血旺，30×60cm，单独主展示，绿色轻爽风格；菜品分量按门店标准，不自行加量。",
        }
    )

    assert compiled["visual_brief_summary"]["main_visual_object"] == "毛血旺"
    assert "主视觉对象：毛血旺" in compiled["one_shot_design_prompt"]


def test_feishu_existing_image_edit_uses_latest_verified_preview(monkeypatch, tmp_path):
    import gateway.image2_feishu_ingress as ingress

    settings = ingress.Image2IngressSettings(
        enabled=True,
        db_path=tmp_path / "image2.sqlite",
        runtime_root=tmp_path / "runtime",
        launch_worker=False,
    )
    event = SimpleNamespace(
        text="修改这张图：主标题用毛笔字，文字排版好看点，参考wiki风格介绍",
        message_id="om_edit",
        message_type="text",
        media_urls=[],
        source=SimpleNamespace(
            platform=SimpleNamespace(value="feishu"),
            chat_id="oc_test",
            root_id=None,
            thread_id=None,
        ),
    )
    source_path = tmp_path / "latest.png"
    Image.new("RGB", (900, 1350), "white").save(source_path)
    captured = {}

    monkeypatch.setattr(
        ingress,
        "build_feishu_message_payload",
        lambda current_event, *, settings: {
            "source_platform": "feishu",
            "feishu_message_id": current_event.message_id,
            "chat_id": "oc_test",
            "root_id": "",
            "thread_id": "",
            "text": current_event.text,
            "source_files": [],
        },
    )
    monkeypatch.setattr(
        ingress,
        "find_latest_verified_image2_preview",
        lambda *args, **kwargs: {
            "task_id": "img2_prev",
            "approved_image_path": str(source_path),
            "approved_image_sha256": "sha",
            "feishu_image_message_id": "om_prev_img",
            "chatgpt_url": "https://chatgpt.com/c/prev",
            "parent_main_visual_object": "毛血旺",
        },
    )

    def enqueue(_settings, payload):
        captured.update(payload)
        return {"task_id": "img2_edit"}

    ack = ingress.handle_image2_feishu_ingress_event(
        event,
        settings=settings,
        enqueue_func=enqueue,
    )

    assert "img2_edit" in str(ack)
    assert captured["chatgpt_continuation_mode"] is True
    assert captured["parent_task_id"] == "img2_prev"
    assert captured["parent_main_visual_object"] == "毛血旺"
    assert captured["source_files"][0]["path"] == str(source_path)
    assert captured["source_files"][0]["source"] == "image2_latest_verified_preview"


def test_existing_image_edit_subject_hint_extracts_dish_name():
    import gateway.image2_feishu_ingress as ingress

    assert ingress._extract_existing_image_edit_subject_hint(
        "在刚才这张毛血旺基础上继续改：主标题用毛笔字"
    ) == "毛血旺"


def test_loose_poster_edit_request_is_existing_image_edit():
    import gateway.image2_feishu_ingress as ingress

    assert ingress._text_looks_like_existing_image_edit(
        "帮我修改下，原汤肉丝粉这个海报左上角的光源更强一点"
    )


def test_feishu_visual_intent_parser_splits_edit_request_fields():
    import gateway.image2_feishu_ingress as ingress

    parsed = ingress.parse_feishu_image2_request_intent(
        "帮我修改下，原汤肉丝粉这个海报左上角的光源更强一点"
    )

    assert parsed["intent"] == "edit_existing_design"
    assert parsed["action"] == "修改"
    assert parsed["subject"] == "原汤肉丝粉"
    assert parsed["asset_type"] == "海报"
    assert parsed["target_area"] == "左上角"
    assert parsed["attribute"] == "光源"
    assert parsed["direction"] == "更强一点"
    assert parsed["source_binding"] == "latest_verified_preview"


def test_feishu_visual_intent_parser_cleans_deictic_subject_prefix():
    import gateway.image2_feishu_ingress as ingress

    parsed = ingress.parse_feishu_image2_request_intent(
        "把刚才那张毛血旺海报标题放大一点"
    )

    assert parsed["intent"] == "edit_existing_design"
    assert parsed["subject"] == "毛血旺"
    assert parsed["target_area"] == "标题"


def test_print_spec_parses_explicit_bleed_mm():
    spec = parse_print_spec("定稿，帮我生成印刷稿，30*60cm,3mm出血")

    assert spec["status"] == "ok"
    assert spec["width_mm"] == 300
    assert spec["height_mm"] == 600
    assert spec["dpi"] == 150
    assert spec["bleed_mm"] == 3


def test_print_spec_defaults_to_three_mm_bleed_and_150dpi():
    spec = parse_print_spec("定稿，帮我生成印刷稿，30*60cm")

    assert spec["status"] == "ok"
    assert spec["dpi"] == 150
    assert spec["bleed_mm"] == 3
    assert spec["target_width_px"] == pixels_for_mm(300, 150)
    assert spec["target_height_px"] == pixels_for_mm(600, 150)


def test_print_spec_swaps_reversible_size_to_match_landscape_approved_preview(tmp_path):
    approved = tmp_path / "approved.png"
    Image.new("RGB", (1542, 1020), "white").save(approved)
    spec = parse_print_spec("定稿，生成印刷稿，40*60cm")

    adjusted = reconcile_print_spec_to_approved_orientation(
        spec,
        approved_image_path=approved,
        request_text="定稿，生成印刷稿，40*60cm",
    )

    assert adjusted["width_mm"] == 600
    assert adjusted["height_mm"] == 400
    assert adjusted["target_width_px"] == pixels_for_mm(600, 150)
    assert adjusted["target_height_px"] == pixels_for_mm(400, 150)
    assert adjusted["orientation_adjustment"] == "swapped_width_height_to_match_approved_preview_orientation"
    assert adjusted["original_width_mm"] == 400
    assert adjusted["original_height_mm"] == 600


def test_print_spec_does_not_swap_when_orientation_is_explicit(tmp_path):
    approved = tmp_path / "approved.png"
    Image.new("RGB", (1542, 1020), "white").save(approved)
    spec = parse_print_spec("定稿，生成竖版印刷稿，40*60cm")

    adjusted = reconcile_print_spec_to_approved_orientation(
        spec,
        approved_image_path=approved,
        request_text="定稿，生成竖版印刷稿，40*60cm",
    )

    assert adjusted["width_mm"] == 400
    assert adjusted["height_mm"] == 600
    assert adjusted["orientation_locked_by_text"] is True


def test_print_spec_honors_explicit_bleed_and_dpi():
    spec = parse_print_spec("定稿，帮我生成印刷稿，30*60cm,5mm出血，200dpi")

    assert spec["status"] == "ok"
    assert spec["dpi"] == 200
    assert spec["bleed_mm"] == 5
    assert spec["target_width_px"] == pixels_for_mm(300, 200)
    assert spec["target_height_px"] == pixels_for_mm(600, 200)


def test_print_request_falls_back_to_latest_chat_preview(monkeypatch, tmp_path):
    import gateway.image2_feishu_ingress as ingress

    settings = ingress.Image2IngressSettings(
        enabled=True,
        db_path=tmp_path / "image2.sqlite",
        runtime_root=tmp_path / "runtime",
        launch_worker=False,
    )
    event = SimpleNamespace(
        text="定稿，帮我生成印刷稿，30*60cm,3mm出血",
        message_id="om_print",
        message_type="text",
        media_urls=[],
        source=SimpleNamespace(
            platform=SimpleNamespace(value="feishu"),
            chat_id="oc_test",
            root_id=None,
            thread_id=None,
        ),
    )
    calls = []

    def fake_find(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("allow_chat_fallback"):
            return {
                "task_id": "img2_latest",
                "approved_image_path": str(tmp_path / "latest.png"),
                "approved_image_sha256": "sha",
                "feishu_image_message_id": "om_img",
                "chatgpt_url": "",
                "generation_title": "",
            }
        return None

    captured = {}
    monkeypatch.setattr(ingress, "find_latest_verified_image2_preview", fake_find)
    monkeypatch.setattr(ingress, "print_approved_from_source_files", lambda source_files: None)
    monkeypatch.setattr(
        ingress,
        "build_feishu_message_payload",
        lambda current_event, *, settings: {
            "source_platform": "feishu",
            "feishu_message_id": current_event.message_id,
            "chat_id": "oc_test",
            "root_id": "",
            "thread_id": "",
            "text": current_event.text,
            "source_files": [],
        },
    )

    def enqueue(_settings, payload):
        captured.update(payload)
        return {"task_id": "img2_print"}

    ack = ingress.handle_image2_feishu_ingress_event(
        event,
        settings=settings,
        enqueue_func=enqueue,
    )

    assert "img2_print" in str(ack)
    assert any(call.get("allow_chat_fallback") for call in calls)
    assert captured["print_request"]["approved_task_id"] == "img2_latest"
    assert captured["print_request"]["spec"]["bleed_mm"] == 3


def test_print_lookup_falls_back_when_preview_has_empty_thread_but_print_has_topic(tmp_path):
    import gateway.image2_feishu_ingress as ingress

    settings = ingress.Image2IngressSettings(
        enabled=True,
        db_path=tmp_path / "image2.sqlite",
        runtime_root=tmp_path / "runtime",
        launch_worker=False,
    )
    store = Image2JobStore(db_path=settings.db_path, runtime_root=settings.runtime_root)
    job = store.enqueue_feishu(
        {
            "task_id": "img2_meicai_preview",
            "source_platform": "feishu",
            "feishu_message_id": "om_meicai_preview",
            "chat_id": "oc_test",
            "root_id": "",
            "thread_id": "",
            "text": "设计个“梅菜扣肉”海报，40*60cm",
            "source_files": [],
        }
    )
    image_path = tmp_path / "meicai_preview.png"
    Image.new("RGB", (1024, 1536), "white").save(image_path)
    image_sha = hashlib.sha256(image_path.read_bytes()).hexdigest()
    worker_result = {
        "delivery_contract": {
            "status": "ready_to_send",
            "image_path": str(image_path),
            "image_sha256": image_sha,
            "reply_to": "om_meicai_preview",
        },
        "delivery_readback": {
            "verified": True,
            "readback_msg_type": "image",
            "message_id": "om_meicai_image",
            "reply_to": "om_meicai_preview",
        },
        "generation_result": {"title": "Image2 API text-to-image", "link": ""},
    }
    (tmp_path / "runtime" / "img2_meicai_preview" / "worker_result.json").write_text(
        json.dumps(worker_result, ensure_ascii=False),
        encoding="utf-8",
    )
    store.mark_readback_verified("img2_meicai_preview")

    strict = ingress.find_latest_verified_image2_preview(
        settings,
        chat_id="oc_test",
        root_id="omt_meicai_print",
        thread_id="omt_meicai_print",
    )
    fallback = ingress.find_latest_verified_image2_preview(
        settings,
        chat_id="oc_test",
        root_id="omt_meicai_print",
        thread_id="omt_meicai_print",
        allow_chat_fallback=True,
    )

    assert strict is None
    assert fallback is not None
    assert fallback["task_id"] == job["task_id"]
    assert fallback["feishu_image_message_id"] == "om_meicai_image"


def test_ack_text_is_specific_for_edit_and_print_jobs():
    import gateway.image2_feishu_ingress as ingress

    edit_ack = ingress.ack_text_for_job(
        {"task_id": "img2_edit"},
        intent="edit_existing_design",
    )
    print_ack = ingress.ack_text_for_job(
        {"task_id": "img2_print"},
        intent="print_final",
        spec={"width_mm": 300, "height_mm": 600, "dpi": 200, "bleed_mm": 3},
    )

    assert "收到修改需求" in edit_ack
    assert "开始修改任务" in edit_ack
    assert "收到定稿需求" in print_ack
    assert "Cloudflare 下载链接" in print_ack
    assert "3mm出血" in print_ack


def test_feishu_intent_extracts_corrected_dish_subject():
    import gateway.image2_feishu_ingress as ingress

    intent = ingress.parse_feishu_image2_request_intent(
        "你是修改成绿色了，但是不是我要的菜品名称和菜品图片，重新生成下茴香猪肉绿色版本设计"
    )

    assert intent["intent"] == "edit_existing_design"
    assert intent["subject"] == "茴香猪肉"


def test_feishu_intent_does_not_treat_negative_change_as_edit():
    import gateway.image2_feishu_ingress as ingress

    intent = ingress.parse_feishu_image2_request_intent(
        "请生成“茴香猪肉”绿色版本单品海报，30*60cm。主体必须是茴香猪肉，不要换菜。"
    )

    assert intent["intent"] == "create_new_design"


def test_feishu_bare_modify_word_is_edit_intent():
    import gateway.image2_feishu_ingress as ingress

    intent = ingress.parse_feishu_image2_request_intent("修改")

    assert intent["intent"] == "edit_existing_design"
    assert intent["source_binding"] == "latest_verified_preview"


def test_source_edit_inherits_explicit_original_size_over_bad_source_ratio(tmp_path):
    source_path = tmp_path / "bad_latest_3x4.png"
    Image.new("RGB", (1024, 1365), "white").save(source_path)
    payload = {
        "source_platform": "feishu",
        "text": "你是修改成绿色了，但是不是我要的菜品名称和菜品图片，重新生成下茴香猪肉绿色版本设计",
        "inherited_aspect_ratio": "1:2",
        "source_files": [{"path": str(source_path), "mime_type": "image/png"}],
        "chatgpt_continuation_mode": True,
    }

    compiled = compile_image2_prompt_payload(payload)

    assert compiled["visual_brief_summary"]["source_edit_mode"] is True
    assert compiled["visual_brief_summary"]["chatgpt_continuation_mode"] is True
    assert compiled["visual_brief_summary"]["aspect_ratio"] == "1:2"
    assert "继续编辑同一个 Image2/ChatGPT 生图会话" in compiled["one_shot_design_prompt"]
    assert "比例 1:2" in compiled["one_shot_design_prompt"]


def test_source_edit_uses_parent_subject_not_change_instruction_as_headline(tmp_path):
    source_path = tmp_path / "tomato_egg.png"
    Image.new("RGB", (1024, 1536), "white").save(source_path)
    payload = {
        "source_platform": "feishu",
        "text": "修改下，菜品上西红柿放多点",
        "parent_main_visual_object": "西红柿炒鸡蛋",
        "source_files": [{"path": str(source_path), "mime_type": "image/png"}],
        "chatgpt_continuation_mode": True,
    }

    compiled = compile_image2_prompt_payload(payload)
    prompt = compiled["one_shot_design_prompt"]

    assert compiled["visual_brief_summary"]["main_visual_object"] == "西红柿炒鸡蛋"
    assert "主视觉对象：西红柿炒鸡蛋" in prompt
    assert "主标题：「西红柿炒鸡蛋」" in prompt
    assert "主标题：「上西红柿放多点」" not in prompt
    assert "明显增加菜品区域中「西红柿」的可见数量/面积/分布" in prompt


def test_feishu_edit_request_inherits_context_size_from_same_subject_history(monkeypatch, tmp_path):
    import gateway.image2_feishu_ingress as ingress

    settings = ingress.Image2IngressSettings(
        enabled=True,
        db_path=tmp_path / "image2.sqlite",
        runtime_root=tmp_path / "runtime",
        launch_worker=False,
    )
    store = Image2JobStore(db_path=settings.db_path, runtime_root=settings.runtime_root)
    original = store.enqueue_feishu(
        {
            "task_id": "img2_original",
            "source_platform": "feishu",
            "feishu_message_id": "om_original",
            "chat_id": "oc_test",
            "root_id": "",
            "thread_id": "",
            "text": "帮我设计个“茴香猪肉”海报，30*60cm",
            "source_files": [],
        }
    )
    store.mark_readback_verified("img2_original")
    source_path = tmp_path / "latest.png"
    Image.new("RGB", (1024, 1365), "white").save(source_path)
    captured = {}
    event = SimpleNamespace(
        text="你是修改成绿色了，但是不是我要的菜品名称和菜品图片，重新生成下茴香猪肉绿色版本设计",
        message_id="om_edit",
        message_type="text",
        media_urls=[],
        source=SimpleNamespace(
            platform=SimpleNamespace(value="feishu"),
            chat_id="oc_test",
            root_id="omt_topic",
            thread_id="omt_topic",
        ),
    )

    monkeypatch.setattr(
        ingress,
        "build_feishu_message_payload",
        lambda current_event, *, settings: {
            "source_platform": "feishu",
            "feishu_message_id": current_event.message_id,
            "chat_id": "oc_test",
            "root_id": "omt_topic",
            "thread_id": "omt_topic",
            "text": current_event.text,
            "source_files": [],
        },
    )
    monkeypatch.setattr(
        ingress,
        "find_latest_verified_image2_preview",
        lambda *args, **kwargs: {
            "task_id": "img2_bad_latest",
            "approved_image_path": str(source_path),
            "approved_image_sha256": "sha",
            "feishu_image_message_id": "om_bad_img",
            "chatgpt_url": "",
        },
    )

    def enqueue(_settings, payload):
        captured.update(payload)
        return {"task_id": "img2_edit"}

    ack = ingress.handle_image2_feishu_ingress_event(
        event,
        settings=settings,
        enqueue_func=enqueue,
    )

    assert "img2_edit" in str(ack)
    assert captured["request_intent"]["intent"] == "edit_existing_design"
    assert captured["chatgpt_continuation_mode"] is True
    assert captured["inherited_aspect_ratio"] == "1:2"
    assert captured["context_constraints"]["task_id"] == original["task_id"]
    assert captured["source_files"][0]["path"] == str(source_path)


def test_print_packager_adds_bleed_canvas_without_blurred_background(tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (1000, 2000), "white").save(source_path)
    spec = parse_print_spec("定稿，帮我生成印刷稿，30*60cm,3mm出血")

    result = package_flat_print_outputs(
        job_dir=tmp_path / "job",
        approved_image_path=source_path,
        spec=spec,
        environ={"IMAGE2_PRINT_SYSTEM_PYTHON": "/Users/market/.hermes/hermes-agent/venv/bin/python"},
    )

    assert result["status"] == "pass"
    assert result["bleed_mm"] == 3
    assert result["content_preserved"] is True
    assert result["aspect_mismatch"] is False
    assert result["scaling_policy"] == "resize_confirmed_preview_to_trim_and_extend_edge_pixels_for_bleed"
    assert result["dpi"] == 150
    assert result["bleed_canvas_width_px"] == pixels_for_mm(306, 150)
    assert result["bleed_canvas_height_px"] == pixels_for_mm(606, 150)
    with Image.open(result["highres_path"]) as highres:
        assert highres.size == (result["bleed_canvas_width_px"], result["bleed_canvas_height_px"])


def test_print_packager_rejects_mismatched_preview_instead_of_padding(tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (1024, 1536), "white").save(source_path)
    spec = parse_print_spec("定稿，帮我生成印刷稿，30*60cm,3mm出血")

    result = package_flat_print_outputs(
        job_dir=tmp_path / "job",
        approved_image_path=source_path,
        spec=spec,
        environ={"IMAGE2_PRINT_SYSTEM_PYTHON": "/Users/market/.hermes/hermes-agent/venv/bin/python"},
    )

    assert result["status"] == "fail"
    assert result["reason"] == "source_aspect_ratio_mismatch"
    assert result["content_preserved"] is False
    assert result["scaling_policy"] == "reject_mismatched_confirmed_preview_before_print_packaging"


def test_print_visual_gate_rejects_text_crowding_trim_edge(tmp_path):
    job_dir = tmp_path / "job"
    highres = job_dir / "print" / "highres" / "highres.png"
    preview = job_dir / "print" / "proof" / "preview_1200.png"
    source = tmp_path / "source.png"
    for path in (highres, preview):
        path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (1000, 2000), (232, 244, 224))
    draw = ImageDraw.Draw(image)
    draw.rectangle((910, 180, 999, 760), fill=(24, 86, 36))
    image.save(highres)
    image.resize((600, 1200)).save(preview)
    Image.new("RGB", (500, 1000), "white").save(source)
    package = {
        "status": "pass",
        "highres_path": str(highres),
        "preview_path": str(preview),
        "target_width_px": 1000,
        "target_height_px": 2000,
        "source_aspect_ratio": 0.5,
        "target_aspect_ratio": 0.5,
        "content_preserved": True,
        "aspect_mismatch": False,
        "dpi": 200,
        "safe_margin_mm": 10,
        "scaling_policy": "resize_confirmed_preview_to_trim_and_extend_edge_pixels_for_bleed",
    }

    result = evaluate_print_visual_gate(
        job_dir=job_dir,
        approved_image_path=source,
        print_source_path=source,
        package_result=package,
        reconstruction_result={"status": "pass"},
    )

    assert result["status"] == "fail"
    assert "text_safe_margin_right_headline_band" in result["reasons"]


def test_print_visual_gate_passes_centered_text_with_safe_margin(tmp_path):
    job_dir = tmp_path / "job"
    highres = job_dir / "print" / "highres" / "highres.png"
    preview = job_dir / "print" / "proof" / "preview_1200.png"
    source = tmp_path / "source.png"
    for path in (highres, preview):
        path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (1000, 2000), (232, 244, 224))
    draw = ImageDraw.Draw(image)
    draw.rectangle((260, 260, 740, 520), fill=(24, 86, 36))
    image.save(highres)
    image.resize((600, 1200)).save(preview)
    Image.new("RGB", (500, 1000), "white").save(source)
    package = {
        "status": "pass",
        "highres_path": str(highres),
        "preview_path": str(preview),
        "target_width_px": 1000,
        "target_height_px": 2000,
        "source_aspect_ratio": 0.5,
        "target_aspect_ratio": 0.5,
        "content_preserved": True,
        "aspect_mismatch": False,
        "dpi": 200,
        "safe_margin_mm": 10,
        "scaling_policy": "resize_confirmed_preview_to_trim_and_extend_edge_pixels_for_bleed",
    }

    result = evaluate_print_visual_gate(
        job_dir=job_dir,
        approved_image_path=source,
        print_source_path=source,
        package_result=package,
        reconstruction_result={"status": "pass"},
    )

    assert result["status"] == "pass"


def test_print_visual_gate_allows_dark_full_bleed_background_without_edge_text(tmp_path):
    job_dir = tmp_path / "job"
    highres = job_dir / "print" / "highres" / "highres.png"
    preview = job_dir / "print" / "proof" / "preview_1200.png"
    source = tmp_path / "source.png"
    for path in (highres, preview):
        path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (1000, 2000), (22, 18, 14))
    draw = ImageDraw.Draw(image)
    draw.rectangle((260, 260, 740, 520), fill=(238, 219, 172))
    image.save(highres)
    image.resize((600, 1200)).save(preview)
    Image.new("RGB", (500, 1000), "white").save(source)
    package = {
        "status": "pass",
        "highres_path": str(highres),
        "preview_path": str(preview),
        "target_width_px": 1000,
        "target_height_px": 2000,
        "source_aspect_ratio": 0.5,
        "target_aspect_ratio": 0.5,
        "content_preserved": True,
        "aspect_mismatch": False,
        "dpi": 200,
        "safe_margin_mm": 10,
        "scaling_policy": "resize_confirmed_preview_to_trim_and_extend_edge_pixels_for_bleed",
    }

    result = evaluate_print_visual_gate(
        job_dir=job_dir,
        approved_image_path=source,
        print_source_path=source,
        package_result=package,
        reconstruction_result={"status": "pass"},
    )

    assert result["status"] == "pass"


def test_candidate_gate_rejects_wrong_aspect_for_explicit_size(tmp_path):
    import json
    from gateway.image2_candidate_gate import evaluate_candidate_gate

    job_dir = tmp_path / "job"
    candidates = job_dir / "candidates"
    candidates.mkdir(parents=True)
    image_path = candidates / "candidate.png"
    Image.new("RGB", (1024, 1536), "white").save(image_path)
    (job_dir / "compiled_prompt.json").write_text(
        json.dumps({"visual_brief_summary": {"aspect_ratio": "1:2"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    result = evaluate_candidate_gate(job_dir=job_dir)

    assert result["status"] == "rejected"
    assert result["decisions"][0]["target_aspect_ratio_label"] == "1:2"
    assert "candidate_aspect_ratio_mismatch" in result["decisions"][0]["reasons"]


def test_text_to_image_selects_image2_api_even_when_cdp_is_configured():
    import gateway.image2_worker as worker

    lane, runner = worker._select_generation_runner(
        source_files=[],
        environ={"CHATGPT_BROWSER_CDP_URL": "http://localhost:9222"},
    )

    assert lane == "image2_api"
    assert runner is worker.run_image2_api_generation


def test_source_image_edit_keeps_cdp_generation_lane(tmp_path):
    import gateway.image2_worker as worker
    from gateway.image2_generation import run_playwright_cdp_generation

    source_path = tmp_path / "source.png"
    Image.new("RGB", (900, 1350), "white").save(source_path)

    lane, runner = worker._select_generation_runner(
        source_files=[{"path": str(source_path), "mime_type": "image/png"}],
        environ={"CHATGPT_BROWSER_CDP_URL": "http://localhost:9222"},
    )

    assert lane == "playwright_cdp"
    assert runner is run_playwright_cdp_generation


def test_image2_api_aspect_maps_one_to_two_posters_to_portrait(tmp_path):
    import json
    from gateway.image2_generation import _image2_api_aspect

    (tmp_path / "compiled_prompt.json").write_text(
        json.dumps({"brief": {"constraints": {"aspect_ratio": "1:2"}}}),
        encoding="utf-8",
    )

    assert _image2_api_aspect(tmp_path) == "portrait"


def test_image2_api_normalizes_generated_preview_to_exact_aspect(tmp_path):
    import json
    from gateway.image2_generation import _normalise_generated_image_to_exact_aspect

    source = tmp_path / "candidate.png"
    Image.new("RGB", (1024, 1536), "white").save(source)
    result = _normalise_generated_image_to_exact_aspect(
        str(source),
        target_label="1:2",
        target_ratio=0.5,
    )

    assert result["status"] == "normalised"
    with Image.open(result["normalised_path"]) as image:
        assert image.size == (768, 1536)
