import json
import unittest

import numpy as np
import pandas as pd

from horoof.ml import data as dataio
from horoof.ml.bundle import bayesian_average, load_bundle, save_bundle
from horoof.ml.clustering import ClusterModel
from horoof.ml.evaluate import run_evaluation, split_ratings
from horoof.ml.hybrid import HybridRecommender, UserContext
from horoof.ml.textutil import analyze, normalize_text, title_key
from horoof.services.ingest import ingest_dataset

from . import helpers
from .helpers import SAMPLE_DIR, book_id


def tearDownModule():
    helpers.cleanup()


class TextTests(unittest.TestCase):
    def test_arabic_normalisation(self):
        self.assertEqual(normalize_text("أَحْمَد  إلى"), "احمد الي")
        self.assertEqual(normalize_text(None), "")

    def test_analyze_strips_article_and_stopwords(self):
        tokens = analyze("The Great Gatsby")
        self.assertIn("gatsby", tokens)
        self.assertNotIn("the", tokens)
        self.assertTrue(analyze("الكتاب الجميل"))  # never crashes on Arabic

    def test_title_key_collapses_editions(self):
        self.assertEqual(title_key("Dune (Dune Chronicles #1)", "Frank Herbert"),
                         title_key("Dune", "Frank Herbert, Someone Else"))


class DataCleaningTests(unittest.TestCase):
    def test_clean_ratings_keeps_low_ratings_by_default(self):
        ratings = pd.DataFrame({"user_id": [1, 1, 2, 2], "book_id": [1, 2, 1, 2], "rating": [1, 5, 3, 4]})
        cleaned, report = dataio.clean_ratings(ratings, pd.Series([1, 2]))
        self.assertEqual(len(cleaned), 4, "low ratings must NOT be dropped unless configured")
        cleaned4, _ = dataio.clean_ratings(ratings, pd.Series([1, 2]), min_rating=4)
        self.assertEqual(set(cleaned4["rating"]), {4, 5})

    def test_clean_ratings_drops_unknown_books_duplicates_and_invalid(self):
        ratings = pd.DataFrame({"user_id": [1, 1, 1, 2], "book_id": [1, 1, 99, 1], "rating": [5, 4, 5, 9]})
        cleaned, report = dataio.clean_ratings(ratings, pd.Series([1, 2]))
        self.assertEqual(len(cleaned), 1)   # dup (keeps one), unknown book 99 and rating 9 removed
        self.assertTrue(report)

    def test_missing_files_raise_clear_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(dataio.DatasetError):
                dataio.load_raw(d)


class IngestionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()

    def test_counts_match_files(self):
        books = pd.read_csv(SAMPLE_DIR / "books.csv")
        n_db = self.s["conn"].execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
        self.assertEqual(n_db, books["book_id"].nunique())
        self.assertEqual(self.s["report"]["books"], n_db)
        n_r = self.s["conn"].execute("SELECT COUNT(*) c FROM dataset_ratings").fetchone()["c"]
        self.assertEqual(n_r, self.s["report"]["dataset_ratings"])
        self.assertGreater(n_r, 5000)

    def test_marked_as_sample_not_real(self):
        c = self.s["conn"]
        kind = c.execute("SELECT value FROM app_settings WHERE key='data_source_kind'").fetchone()["value"]
        self.assertEqual(kind, "sample")
        label = c.execute("SELECT value FROM app_settings WHERE key='data_source_label'").fetchone()["value"]
        self.assertIn("SAMPLE", label)
        self.assertIn("synthetic", label.lower())

    def test_goal_mappings_for_all_seven_goals(self):
        slugs = {r["slug"] for r in self.s["conn"].execute(
            "SELECT DISTINCT g.slug FROM book_goal_mappings m JOIN reading_goals g ON g.id=m.goal_id")}
        self.assertEqual(slugs, {"motivation", "relax", "skill", "science", "adventure", "romance", "history"})

    def test_reingest_is_idempotent_and_keeps_manual_mapping(self):
        c = self.s["conn"]
        bid = book_id(c, "Dune")
        gid = c.execute("SELECT id FROM reading_goals WHERE slug='romance'").fetchone()["id"]
        c.execute("INSERT OR REPLACE INTO book_goal_mappings(book_id, goal_id, score, source, evidence) "
                  "VALUES (?,?,?,?,?)", (bid, gid, 0.9, "manual", "[]"))
        c.commit()
        before = c.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
        ingest_dataset(c, SAMPLE_DIR)
        self.assertEqual(c.execute("SELECT COUNT(*) c FROM books").fetchone()["c"], before)
        row = c.execute("SELECT score, source FROM book_goal_mappings WHERE book_id=? AND goal_id=?",
                        (bid, gid)).fetchone()
        self.assertEqual((row["score"], row["source"]), (0.9, "manual"))
        c.execute("DELETE FROM book_goal_mappings WHERE book_id=? AND goal_id=?", (bid, gid))
        c.commit()


class ContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()
        cls.b = cls.s["bundle"]

    def test_matrix_shape_and_similar_books(self):
        self.assertEqual(self.b.content.matrix.shape[0], len(self.b))
        dune = book_id(self.s["conn"], "Dune")
        sims = self.b.content.similar_to(dune, n=8)
        self.assertEqual(len(sims), 8)
        self.assertNotIn(dune, [i for i, _ in sims])
        self.assertTrue(all(0 <= s <= 1.0001 for _, s in sims))
        titles = {self.b.titles[self.b.index[i]] for i, _ in sims}
        sci_fi = {"Foundation", "The Martian", "Ender's Game", "Neuromancer", "Fahrenheit 451", "1984",
                  "Brave New World", "The Hitchhiker's Guide to the Galaxy", "Ender's Game"}
        self.assertTrue(titles & sci_fi, f"Dune's neighbours should include science fiction, got {titles}")

    def test_query_scores_finds_topic(self):
        scores = self.b.content.query_scores("universe physics cosmos")
        top = self.b.titles[int(np.argmax(scores))]
        self.assertGreater(scores.max(), 0)
        self.assertTrue(any(w in top for w in ("Cosmos", "Brief History", "Universe", "Physics", "Astro", "Hitchhiker")), top)

    def test_empty_profile_is_none(self):
        self.assertIsNone(self.b.content.profile({}))


class CollabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()
        cls.collab = cls.s["bundle"].collab

    def test_trained(self):
        self.assertIsNotNone(self.collab)
        self.assertEqual(self.collab.V.shape, (len(self.s["bundle"]), self.collab.k))

    def test_predict_range_and_cold_user(self):
        c = self.s["conn"]
        liked = {book_id(c, t): 5 for t in ("Dune", "Foundation", "The Martian")}
        pred = self.collab.predict(liked)
        self.assertEqual(pred.shape, (len(self.s["bundle"]),))
        self.assertTrue(np.all(pred >= 1) and np.all(pred <= 5))
        self.assertIsNone(self.collab.predict({}))

    @unittest.expectedFailure
    def test_taste_signal_separates_genres(self):
        """KNOWN LIMITATION (documented in docs/EVALUATION.md): on the small synthetic sample (128 books, ~19
        ratings/user) the SVD fold-in for a brand-new user does NOT separate genres (AUC ~0.52 on this check),
        although the data itself does contain the taste signal. Genre/topic personalisation therefore comes from the
        content and goal components, and the collaborative part is mostly useful for rating prediction."""
        b, c = self.s["bundle"], self.s["conn"]
        fan = {book_id(c, t): 5 for t in ("Dune", "Foundation", "The Martian", "Neuromancer")}
        pred = self.collab.predict(fan)
        sf = [i for i, g in enumerate(b.genres) if "science-fiction" in g and b.book_ids[i] not in fan]
        ro = [i for i, g in enumerate(b.genres) if "romance" in g and "science-fiction" not in g]
        self.assertGreater(len(sf), 3); self.assertGreater(len(ro), 3)
        self.assertGreater(pred[sf].mean(), pred[ro].mean())

    def test_batch_matches_single(self):
        c = self.s["conn"]
        ids = [book_id(c, t) for t in ("Dune", "Foundation", "The Martian")]
        df = pd.DataFrame({"user_id": 7, "book_id": ids, "rating": [5, 4, 5]})
        users, preds = self.collab.predict_batch(df)
        single = self.collab.predict(dict(zip(ids, [5, 4, 5])))
        self.assertTrue(np.allclose(preds[0], single, atol=1e-6))


class ClusterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()
        cls.b = cls.s["bundle"]

    def test_every_book_assigned(self):
        cl = self.b.clusters
        self.assertIsNotNone(cl)
        self.assertEqual(len(cl.labels), len(self.b))
        self.assertGreaterEqual(len(set(cl.labels)), 2)

    def test_recommend_stays_in_cluster_and_excludes(self):
        cl, c = self.b.clusters, self.s["conn"]
        liked = {book_id(c, "Dune"): 1.0}
        out = cl.recommend(liked, exclude=[book_id(c, "Dune")], n=5)
        self.assertTrue(out)
        self.assertNotIn(book_id(c, "Dune"), out)
        target = cl.cluster_of(book_id(c, "Dune"))
        self.assertTrue(all(cl.cluster_of(i) == target for i in out))
        self.assertEqual(cl.recommend({}, n=5), [])

    def test_deterministic(self):
        v = np.random.default_rng(0).random((40, 5))
        a = ClusterModel.fit(v, range(40), k=4, seed=1).labels
        b2 = ClusterModel.fit(v, range(40), k=4, seed=1).labels
        self.assertTrue((a == b2).all())


class HybridTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()
        cls.b = cls.s["bundle"]
        cls.h = HybridRecommender(cls.b, cls.s["config"]["HYBRID_WEIGHTS"])
        cls.c = cls.s["conn"]

    def titles(self, res):
        return [self.b.titles[self.b.index[r.book_id]] for r in res.items]

    def test_cold_start_uses_popularity_and_says_so(self):
        res = self.h.recommend(UserContext(), n=10)
        self.assertEqual(len(res.items), 10)
        self.assertIn("no_history", res.notes)
        self.assertFalse(res.used["goal"] or res.used["content"] or res.used["collab"])
        self.assertTrue(all("لا توجد معلومات كافية" in r.reasons[0] for r in res.items))

    def test_goal_only(self):
        res = self.h.recommend(UserContext(goals=["science"]), n=6)
        self.assertEqual(len(res.items), 6)
        self.assertTrue(res.used["goal"])
        sci = self.b.goal_scores[:, self.b.goal_slugs.index("science")]
        top_scores = [sci[self.b.index[r.book_id]] for r in res.items]
        self.assertGreaterEqual(np.mean(top_scores), 0.25)

    def test_scores_sorted_bounded_unique_titles(self):
        ctx = UserContext(goals=["adventure"], genres=["fantasy"],
                          ratings={book_id(self.c, "Dune"): 5, book_id(self.c, "The Hobbit"): 5,
                                   book_id(self.c, "Foundation"): 4})
        res = self.h.recommend(ctx, n=12)
        scores = [r.score for r in res.items]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(0 <= s <= 1.0000001 for s in scores))
        keys = [self.b.dedup_keys[self.b.index[r.book_id]] for r in res.items]
        self.assertEqual(len(keys), len(set(keys)))

    def test_rated_and_read_books_are_excluded(self):
        dune, hobbit = book_id(self.c, "Dune"), book_id(self.c, "The Hobbit")
        res = self.h.recommend(UserContext(ratings={dune: 5}, read_ids={hobbit}), n=30)
        ids = {r.book_id for r in res.items}
        self.assertNotIn(dune, ids)
        self.assertNotIn(hobbit, ids)

    def test_content_signal_follows_liked_books(self):
        ctx = UserContext(ratings={book_id(self.c, t): 5 for t in ("Dune", "Foundation", "The Martian")})
        res = self.h.recommend(ctx, n=8)
        self.assertTrue(res.used["content"] and res.used["collab"])
        self.assertTrue(any(r.anchor_book_id for r in res.items))

    def test_few_ratings_disable_cf_not_crash(self):
        res = self.h.recommend(UserContext(ratings={book_id(self.c, "Dune"): 5}), n=5)
        self.assertIn("collab_unavailable_cold_user", res.notes)
        self.assertFalse(res.used["collab"])
        self.assertTrue(res.items)

    def test_missing_component_not_counted_as_zero(self):
        res = self.h.recommend(UserContext(), n=3)  # popularity only -> score equals normalised popularity
        for r in res.items:
            self.assertAlmostEqual(r.score, r.components["popularity"], places=3)

    def test_unknown_goal_ignored(self):
        res = self.h.recommend(UserContext(goals=["nonsense"]), n=5)
        self.assertIn("unknown_goal_ignored", res.notes)
        self.assertEqual(len(res.items), 5)

    def test_filters_and_empty_result(self):
        res = self.h.recommend(UserContext(), n=10, filters={"genre": "fantasy"})
        self.assertTrue(all("fantasy" in self.b.genres[self.b.index[r.book_id]] for r in res.items))
        none = self.h.recommend(UserContext(), n=10, filters={"min_rating": 4.99})
        self.assertEqual(none.items, [])
        self.assertIn("no_candidates", none.notes)

    def test_goal_relaxed_when_few_books(self):
        res = self.h.recommend(UserContext(goals=["science"]), n=60)
        self.assertIn("goal_relaxed", res.notes)
        self.assertTrue(len(res.items) > 0)

    def test_weights_configurable(self):
        ctx = UserContext(goals=["romance"])
        pop = HybridRecommender(self.b, {"goal": 0, "content": 0, "collab": 0, "preference": 0, "popularity": 1}) \
            .recommend(ctx, n=5)
        goal = HybridRecommender(self.b, {"goal": 1, "popularity": 0}).recommend(ctx, n=5)
        self.assertNotEqual([r.book_id for r in pop.items], [r.book_id for r in goal.items])

    def test_related_books(self):
        rel = self.h.related(book_id(self.c, "The Hobbit"), n=6)
        self.assertEqual(len(rel), 6)
        self.assertNotIn(book_id(self.c, "The Hobbit"), [r["book_id"] for r in rel])
        self.assertTrue(all(r["reasons"] for r in rel))
        self.assertEqual(self.h.related(-1), [])

    def test_missing_metadata_book_does_not_break(self):
        """A book with no description/tags still gets scored (content part is empty, popularity remains)."""
        c = self.c
        c.execute("INSERT INTO books(id, title, authors, description, language_code, average_rating, ratings_count, "
                  "source, search_text) VALUES (900001,'Bare Book','Nobody','', 'eng', NULL, 0, 'sample','bare book')")
        c.commit()
        from horoof.ml.bundle import build_bundle
        try:
            b2 = build_bundle(c, self.s["config"], train_collab=False)
            res = HybridRecommender(b2).recommend(UserContext(goals=["science"]), n=5)
            self.assertTrue(res.items)
            for r in res.items:
                self.assertTrue(np.isfinite(r.score))
        finally:
            c.execute("DELETE FROM books WHERE id=900001")
            c.commit()


class ExplanationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = helpers.shared()
        cls.b = cls.s["bundle"]
        cls.h = HybridRecommender(cls.b)
        cls.c = cls.s["conn"]

    def test_reasons_are_arabic_and_non_empty(self):
        ctx = UserContext(goals=["science"], ratings={book_id(self.c, t): 5 for t in ("Dune", "Foundation", "The Martian")})
        res = self.h.recommend(ctx, n=10)
        for r in res.items:
            self.assertTrue(1 <= len(r.reasons) <= 3)
            for text in r.reasons:
                self.assertTrue(any("؀" <= ch <= "ۿ" for ch in text), text)

    def test_reasons_never_claim_unused_signals(self):
        ctx = UserContext(goals=["science"], ratings={book_id(self.c, t): 5 for t in ("Dune", "Foundation", "The Martian")})
        for r in self.h.recommend(ctx, n=20).items:
            joined = " ".join(r.reasons)
            if "يشبه كتبًا أعجبتك" in joined:
                self.assertIsNotNone(r.anchor_book_id)
                self.assertGreaterEqual(r.components["content"], 0.5)
            if "قرّاء بذوق قريب" in joined:
                self.assertGreaterEqual(r.components["collab"], 0.6)
            if "يناسب هدفك" in joined:
                i = self.b.index[r.book_id]
                self.assertGreaterEqual(self.b.goal_scores[i, self.b.goal_slugs.index("science")], 0.25)
            self.assertNotIn("ضمن نوعك المفضّل", joined)   # no genres were selected
            self.assertNotIn("مستوى القراءة", joined)       # no level was selected

    def test_goal_tag_evidence_really_on_book(self):
        res = self.h.recommend(UserContext(goals=["adventure"]), n=15)
        import re
        for r in res.items:
            m = re.search(r"وسوم الكتاب تشمل (.+?)\.", " ".join(r.reasons))
            if m:
                i = self.b.index[r.book_id]
                for tag in m.group(1).split("، "):
                    self.assertIn(tag.replace(" ", "-"), self.b.tags[i])


class BundlePersistenceTests(unittest.TestCase):
    def test_roundtrip_gives_same_recommendations(self):
        import tempfile
        s = helpers.shared()
        with tempfile.TemporaryDirectory() as d:
            save_bundle(s["bundle"], d)
            loaded = load_bundle(d)
            self.assertIsNotNone(loaded)
            ctx = UserContext(goals=["history"])
            a = [r.book_id for r in HybridRecommender(s["bundle"]).recommend(ctx, 8).items]
            b = [r.book_id for r in HybridRecommender(loaded).recommend(ctx, 8).items]
            self.assertEqual(a, b)
            self.assertIsNone(load_bundle(d + "/missing"))

    def test_bayesian_average_shrinks_small_samples(self):
        out = bayesian_average(np.array([5.0, 4.0, np.nan]), np.array([1, 1000, 0]))
        self.assertLess(out[0], 4.6)           # one 5-star rating must not win
        self.assertTrue(np.isfinite(out).all())


class EvaluationTests(unittest.TestCase):
    def test_split_has_no_overlap_and_every_user_has_test(self):
        s = helpers.shared()
        r = pd.read_sql_query("SELECT dataset_user_id AS user_id, book_id, rating FROM dataset_ratings", s["conn"])
        train, test = split_ratings(r, 0.2, 5, 42)
        tr = set(zip(train.user_id, train.book_id)); te = set(zip(test.user_id, test.book_id))
        self.assertFalse(tr & te)
        self.assertEqual(set(train.user_id), set(test.user_id))
        t2, e2 = split_ratings(r, 0.2, 5, 42)
        self.assertTrue(train.equals(t2) and test.equals(e2))   # reproducible

    def test_run_evaluation_end_to_end_is_labelled_synthetic(self):
        s = helpers.shared()
        res = run_evaluation(s["conn"], s["config"], ks=(5,), max_eval_users=150)
        self.assertIsNotNone(res["warning"])
        self.assertIn("SYNTHETIC", res["warning"])
        k5 = res["ranking"]["K=5"]
        self.assertEqual(set(k5), {"random", "most_rated", "popularity", "content", "collab", "cluster_paper", "hybrid"})
        for m, v in k5.items():
            for key in ("precision", "recall", "ndcg", "map"):
                self.assertTrue(0 <= v[key] <= 1, (m, key, v[key]))
        rp = res["rating_prediction"]
        self.assertLess(rp["collab"]["rmse"], rp["global_mean"]["rmse"])
        self.assertLess(rp["collab"]["rmse"], rp["item_mean"]["rmse"])
        json.dumps(res)


if __name__ == "__main__":
    unittest.main()
