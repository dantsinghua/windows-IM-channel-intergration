"""Offline redacted UI-frame replays. No subprocess or device call is permitted."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
import check_known_private_route as route

BOOK=("book-window",route.BOOK)
MAIN=("home-window",route.MAIN)
R=[(10,10,30,30)]
CHROME={"native_friends_title":R,"left_button":R}
FULL={**CHROME,"scoped_book":R,"search_exact":R}
CONTACTS={"book_on":R,"home":R,"my_friends":R}
HOME={"home_on":R,"book":R,"work":R,"mine":R}


class RestoreTests(unittest.TestCase):
    def replay(self,frames):
        actions=[];evidence={};times=[0.];index=[0]
        def snap():
            at=index[0];index[0]+=1;times[0]+=1
            return frames[min(at,len(frames)-1)]
        with patch.object(route,"snap",snap), patch.object(route.time,"sleep",lambda v:None), \
                patch.object(route.time,"monotonic",lambda:times[0]):
            result=route.restore_route({"book":BOOK,"entered_book":True},False,evidence,lambda:None,
                                       lambda w,b:actions.append(("tap",w)),lambda w:actions.append(("back",w)))
        return result,actions

    def test_delayed_chrome_then_single_toolbar_action(self):
        ok,actions=self.replay([(BOOK,{}),(BOOK,{}),(BOOK,{"native_friends_title":R}),
                                (BOOK,CHROME),(BOOK,{}),(BOOK,FULL),(BOOK,FULL),
                                (MAIN,{}),(MAIN,CONTACTS),(MAIN,CONTACTS),(MAIN,HOME)])
        self.assertTrue(ok)
        self.assertEqual(actions,[("tap",BOOK),("tap",MAIN)])

    def test_missing_toolbar_never_falls_back_to_system_back(self):
        ok,actions=self.replay([(BOOK,{"native_friends_title":R,"scoped_book":R,"search_exact":R})])
        self.assertFalse(ok);self.assertEqual(actions,[])

    def test_unchanged_filtered_or_transient_rows_do_not_cause_second_tap(self):
        ok,actions=self.replay([(BOOK,FULL),(BOOK,CHROME),(BOOK,FULL)])
        self.assertFalse(ok);self.assertEqual(actions,[("tap",BOOK)])

    def test_changed_search_is_not_owned(self):
        ok,actions=self.replay([(BOOK,{**CHROME,"scoped_book":R,"foreign_search_value":R})])
        self.assertFalse(ok);self.assertEqual(actions,[])

    def test_true_change_to_empty_search_permits_one_separate_step(self):
        empty={**CHROME,"scoped_book":R,"empty_search_field":R}
        ok,actions=self.replay([(BOOK,FULL),(BOOK,CHROME),(BOOK,empty),(BOOK,empty),
                                (BOOK,empty),(MAIN,CONTACTS),(MAIN,HOME)])
        self.assertTrue(ok);self.assertEqual(actions,[("tap",BOOK),("tap",BOOK),("tap",MAIN)])


if __name__=="__main__":
    unittest.main()
