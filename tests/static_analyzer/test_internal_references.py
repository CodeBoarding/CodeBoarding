from static_analyzer.internal_references import parent_qualified_name


def test_parent_qualified_name_strips_member_and_signature():
    assert parent_qualified_name("pkg.Dog.__init__") == "pkg.Dog"
    assert parent_qualified_name("pkg.Dog(args).run") == "pkg.Dog"
    assert parent_qualified_name("standalone") == ""
