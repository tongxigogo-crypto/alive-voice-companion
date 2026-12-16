import types
import unittest
from core.providers.tts.doubao_v3 import TTSProvider, SCENE_CONFIG_MAP

class PersonaTtsTests(unittest.TestCase):
    def provider(self, emotion=None, text="", scene=None):
        p=TTSProvider.__new__(TTSProvider)
        p.conn=types.SimpleNamespace(last_asr_emotion=emotion,last_user_text=text,current_scene=scene)
        return p

    def test_sad_and_tired_are_gentle_without_contempt(self):
        for emotion,text in [("SAD",""),("SIGH",""),("CRY",""),(None,"我好累"),(None,"今天受委屈了")]:
            with self.subTest(emotion=emotion,text=text):
                scene,contexts,*_=self.provider(emotion,text)._settle_scene_and_params()
                self.assertEqual(scene,"耳语")
                self.assertIn("温柔","".join(contexts))
                self.assertNotIn("嫌弃","".join(contexts))

    def test_angry_user_is_not_automatically_arguing(self):
        for emotion,text in [("ANGRY",""),(None,"今天气死了")]:
            scene,contexts,*_=self.provider(emotion,text)._settle_scene_and_params()
            self.assertEqual(scene,"耳语")
            self.assertNotIn("不耐烦","".join(contexts))

    def test_happy_and_neutral_are_warm(self):
        self.assertEqual(self.provider("HAPPY")._settle_scene_and_params()[0],"轻快")
        scene,contexts,rate,pitch=self.provider()._settle_scene_and_params()
        self.assertEqual((scene,rate,pitch),("默认",0,0))
        self.assertIn("温柔","".join(contexts))
        self.assertNotIn("冷淡","".join(contexts))

    def test_explicit_scenes_keep_existing_numeric_parameters(self):
        expected={"吵架":(10,1),"嫌弃":(5,2),"压抑":(-15,-2),
                  "耳语":(-20,-3),"轻快":(8,2),"默认":(0,0)}
        for scene,params in expected.items():
            self.assertEqual((SCENE_CONFIG_MAP[scene]["speech_rate"],SCENE_CONFIG_MAP[scene]["pitch"]),params)
            _,_,rate,pitch=self.provider(scene=scene)._settle_scene_and_params()
            self.assertEqual((rate,pitch),params)
        self.assertNotIn("愤怒嫌弃","".join(SCENE_CONFIG_MAP["嫌弃"]["context_texts"]))

if __name__=="__main__":unittest.main()
