from src.document_parser import ParsedDocument
from src.report_validator import _parse_fact_checker_response, check_numeric_grounding


def test_check_numeric_grounding_flags_number_not_in_source():
    report = "Revenue was $5,432,100 in the quarter."
    sources = {"https://example.com/1": ParsedDocument(text="The company reported strong growth.")}

    issues = check_numeric_grounding(report, sources)

    assert len(issues) == 1
    assert issues[0].severity == "blocking"
    assert "5,432,100" in issues[0].claim


def test_check_numeric_grounding_passes_when_number_present_in_source():
    report = "Revenue was $5,432,100 in the quarter."
    sources = {"https://example.com/1": ParsedDocument(text="Revenue was $5,432,100, up year over year.")}

    issues = check_numeric_grounding(report, sources)

    assert issues == []


def test_check_numeric_grounding_ignores_short_numbers_like_quarter_labels():
    report = "Q3 results were released alongside the 10-K."
    sources = {"https://example.com/1": ParsedDocument(text="Nothing relevant here.")}

    issues = check_numeric_grounding(report, sources)

    assert issues == []


def test_parse_fact_checker_response_no_issues():
    assert _parse_fact_checker_response("NO_ISSUES") == []
    assert _parse_fact_checker_response("") == []


def test_parse_fact_checker_response_parses_blocking_and_warning_lines():
    response = (
        "BLOCKING: revenue of $10 million -- not found in any source document\n"
        "WARNING: quote attributed to CEO -- paraphrased loosely from source\n"
    )

    issues = _parse_fact_checker_response(response)

    assert len(issues) == 2
    assert issues[0].severity == "blocking"
    assert issues[0].claim == "revenue of $10 million"
    assert issues[1].severity == "warning"
