from app.models.file import FileTag
from app.services.tag_suggestion_service import _StreamKeywordAnalyzer


def test_saved_tag_is_a_complete_token_and_not_global_state() -> None:
    word = "星际知识编排平台"
    analyzer = _StreamKeywordAnalyzer(
        document_format="plain_text", existing_tags=[FileTag(tag_id="custom", tag_name=word)]
    )
    assert list(analyzer.tokenizer.cut(word)) == [word]
    analyzer.feed(word)
    analyzer.finish()
    assert word in analyzer.term_stats
    assert analyzer.tag_counts["custom"] == 1

    other = _StreamKeywordAnalyzer(document_format="plain_text", existing_tags=[])
    assert not other.tokenizer.FREQ.get(word)
    assert list(other.tokenizer.cut(word)) != [word]
