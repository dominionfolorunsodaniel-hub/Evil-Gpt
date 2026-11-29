from vyra_memory import rank_memories, tokens


def rows(*texts):  # newest first, like the database query returns them
    return [{"memory": t} for t in texts]


def test_short_lists_are_returned_untouched():
    r = rows("a", "b", "c")
    assert rank_memories("anything", r, limit=12) == r


def test_best_match_is_picked_even_if_old():
    mems = rows(*[f"likes number {i} topics" for i in range(30)])
    mems.append({"memory": "Allergic to peanuts and shellfish"})  # oldest
    out = rank_memories("what snacks are safe given my peanut allergy", mems, limit=5)
    assert {"memory": "Allergic to peanuts and shellfish"} in out


def test_plural_and_ing_forms_match():
    for a, b in [("shoes", "shoe"), ("running", "run"), ("cities", "city"), ("boxes", "box"), ("studies", "study"), ("falling", "fall"), ("buses", "bus")]:
        assert tokens(a) == tokens(b), (a, b, tokens(a), tokens(b))


def test_rare_words_beat_common_words():
    mems = rows(*["the user works at a company on projects" for _ in range(20)])
    mems.append({"memory": "Building a cassava flour business in Ibadan"})
    out = rank_memories("help with my cassava business plan", mems, limit=4)
    assert {"memory": "Building a cassava flour business in Ibadan"} in out


def test_fills_with_newest_and_respects_limit():
    mems = rows(*[f"fact {i} about gardening" for i in range(40)])
    out = rank_memories("zzz unrelated", mems, limit=12)
    assert len(out) == 12
    assert out == mems[:12]  # nothing matched, so it is simply the 12 newest


def test_no_duplicates():
    mems = rows(*[f"coffee preference {i}" for i in range(40)])
    out = rank_memories("coffee", mems, limit=12)
    assert len(out) == len({id(x) for x in out}) == 12


def test_empty_question_or_memory_does_not_crash():
    mems = rows(*["" for _ in range(20)])
    assert len(rank_memories("", mems, limit=5)) == 5
