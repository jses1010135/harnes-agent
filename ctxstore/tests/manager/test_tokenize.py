from ctxstore.tokenize import fts_query, tokenize


def test_tokenize_identifier():
    assert set("get user name getusername".split()) <= set(tokenize("getUserName").split())


def test_tokenize_snake_case_and_acronym():
    assert {"get", "user", "get_user"} <= set(tokenize("get_user").split())
    assert {"http", "server", "httpserver"} <= set(tokenize("HTTPServer").split())


def test_fts_query_quotes_terms_and_joins_with_or():
    assert fts_query("Hello AND world") == '"hello" OR "and" OR "world"'
    assert fts_query("") is None
    assert fts_query('" * ( -') is None


def test_guessed_chinese_words_also_give_their_characters():
    # jieba guesses "請假" as one word on its own but splits it inside a sentence.
    alone = set(tokenize("請假").split())
    sentence = set(tokenize("員工請假需提前三天申請").split())
    assert {"請", "假"} <= alone & sentence
