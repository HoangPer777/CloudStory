import unittest

from cloudstory.story.prompts import (
    STORY_PROMPT_VERSION,
    STORY_SYSTEM_PROMPT,
    build_panel_image_prompt,
    build_story_user_prompt,
)


class StoryPromptTests(unittest.TestCase):
    def test_story_prompt_requires_full_five_beat_story_and_specific_panels(self):
        prompt = build_story_user_prompt("Một ngày mưa")
        self.assertEqual(STORY_PROMPT_VERSION, "may-story-generation/v3")
        for required in (
            "hook", "phát triển", "bước ngoặt", "cao trào", "payoff",
            "hành động cụ thể", "một hình riêng", "Mây 8 tuổi",
        ):
            self.assertIn(required, prompt)
        self.assertIn("đúng 5 panel", prompt)
        self.assertIn("DRAFT_UNAPPROVED", STORY_SYSTEM_PROMPT)

    def test_image_prompt_includes_identity_style_scene_and_ambiguity_guards(self):
        prompt = build_panel_image_prompt("Tập thử", {
            "setting": "Góc phòng buổi chiều",
            "action": "Mây ngẩng lên khỏi bức tranh",
            "emotion": "Ngạc nhiên",
            "camera": "Trung cảnh ngang tầm mắt",
            "image_prompt": "Quạt đứng yên phía sau Mây",
        }, story_theme="Niềm vui nhỏ", story_summary="Mây tìm thấy một niềm vui bất ngờ.")
        for required in (
            "vertical 2:3", "large oval eyes", "moss-green bib overalls",
            "left/right side", "colored-pencil", "ordinary Vietnamese childhood",
            "Góc phòng buổi chiều", "Mây ngẩng lên khỏi bức tranh",
            "Trung cảnh ngang tầm mắt", "Quạt đứng yên phía sau Mây",
            "Do not add written Vietnamese", "CENTRAL THEME: Niềm vui nhỏ",
            "STORY CONTEXT FOR TONE ONLY: Mây tìm thấy một niềm vui bất ngờ.",
        ):
            self.assertIn(required, prompt)
        self.assertIn("Do not invent people, actions, props", prompt)


if __name__ == "__main__":
    unittest.main()
