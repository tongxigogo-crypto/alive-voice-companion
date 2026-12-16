import os,tempfile,json,sys
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from datetime import date
with tempfile.TemporaryDirectory(prefix='ame-memory-check-') as d:
 os.environ.update(XFY_MEMORY_DIR=d,AME_PREF_PATH=d+'/ame.json',XFY_STATE_DIR=d+'/private')
 from core.utils import memory_obsidian as m
 from core.utils.ame_preferences import save_preferences
 from core.utils.dialogue import Dialogue,Message
 assert Path(m.VAULT_DIR)==Path(d)
 assert not m.get_memory_card_for_prompt()
 q=SimpleNamespace(sentence_id='unit-test',turn_user_meta={},last_user_text='我每天练习拼写。',tts=SimpleNamespace(get_tts_text=lambda _: '一起练习。'))
 assert m.record_dialogue_event(q)
 m._event_queue.join()
 assert not m.record_dialogue_event(q)
 q.is_autonomous_task=True
 q.sentence_id='ignore'
 assert not m.record_dialogue_event(q)
 assert '拼写' in str(m.read_recent_events(keywords='拼写'))
 state=Path(m.STATE_PATH)
 with patch.object(m,'distill_memory_with_llm',return_value=None):assert not m.run_memory_distillation()
 assert not state.exists()
 facts=[dict(text='老大每天练习拼写',last=date.today().isoformat(),hits=1)]
 with patch.object(m,'distill_memory_with_llm',return_value=facts) as f:
  with patch.object(m,'write_memory_card',side_effect=OSError('fixture')):
   try:m.run_memory_distillation()
   except OSError:pass
  assert not state.exists()
  assert '拼写' in m.run_memory_distillation()
  assert f.call_count==2 and '拼写' in f.call_args[0][0]
  assert state.exists()
  m.run_memory_distillation()
  assert f.call_count==2
 assert '拼写' in m.get_memory_card_for_prompt()
 save_preferences(user_call_name='测试同学',assistant_name='测试搭子')
 dialog=Dialogue()
 dialog.put(Message('system','测试'))
 dialog.put(Message('user','我喜欢什么？'))
 text=str(dialog.get_llm_dialogue_with_memory())
 assert '测试同学' in text and '测试搭子' in text and '每天练习拼写' in text
 print('PASS write, recall, dedup, autonomous exclusion, API retry, storage retry, checkpoint, injection, preference')
