import pytest

from static_analyzer.clustering.names.tokens import (
    humanize,
    identifier_path_names,
    is_natural_name,
    segments,
    stem,
    tokenize,
)


class TestTokenize:
    def test_camel_case(self):
        assert tokenize("IncidentRepository") == ("Incident", "Repository")

    def test_run_of_capitals_is_one_word(self):
        assert tokenize("HTTPServerFactory") == ("HTTP", "Server", "Factory")

    def test_snake_and_kebab_case(self):
        assert tokenize("open_incident-handler") == ("open", "incident", "handler")

    def test_interface_prefix_is_dropped(self):
        assert tokenize("IScheduleQuery") == ("Schedule", "Query")

    def test_a_word_starting_with_i_is_not_an_interface(self):
        assert tokenize("Incident") == ("Incident",)
        assert tokenize("IO") == ("IO",)
        assert tokenize("IOException") == ("IO", "Exception")
        assert tokenize("IDGenerator") == ("ID", "Generator")

    def test_bare_numbers_are_not_words(self):
        assert tokenize("docx_0") == ("docx",)
        assert tokenize("v1alpha1") == ("v1alpha1",)

    def test_parameter_list_generics_and_arity_are_dropped(self):
        assert tokenize("Add(int value)") == ("Add",)
        assert tokenize("Repository<TEntity>") == ("Repository",)
        assert tokenize("Handler<Dictionary<string, Order>>") == ("Handler",)
        assert tokenize("Repository`1") == ("Repository",)


class TestStem:
    def test_folds_inflections_onto_one_word(self):
        assert stem("Ordering") == stem("Orders") == stem("Order")
        assert stem("Postmortems") == stem("Postmortem")
        assert stem("Queries") == stem("Query")

    def test_keeps_the_e_of_a_word_ending_in_es(self):
        """``Services`` must meet ``Service``; stripping ``es`` blindly left ``servic``."""
        assert stem("Services") == stem("Service")
        assert stem("Types") == stem("Type")
        assert stem("Classes") == stem("Class")

    def test_leaves_a_short_word_alone(self):
        assert stem("Bus") == "bus"

    def test_is_idempotent(self):
        """A plural of an -ing word must reach the same stem as the -ing word, or role words miss."""
        assert stem("Mappings") == stem("Mapping") == stem(stem("Mappings"))
        assert stem("Settings") == stem("Setting")


class TestSegments:
    def test_parameter_lists_and_generics_stay_whole(self):
        assert segments("Basket.API.Grpc.BasketService.Get(Dictionary<string, Foo.Bar> a)", ".") == [
            "Basket",
            "API",
            "Grpc",
            "BasketService",
            "Get(Dictionary<string, Foo.Bar> a)",
        ]

    def test_empty_parts_are_dropped(self):
        assert segments("a..b", ".") == ["a", "b"]


# Component names that shipped in CodeBoarding PR comments and committed analyses, Sep-Oct 2026.
SHIPPED_IDENTIFIERS = [
    "billing_jobs",
    "action_scripts",
    "action_support_scripts",
    "monitoring_and_telemetry",
    "repository-and-git-utilities",
    "static-analysis-engine",
    "PetTypeRepository",
    "ClientApp",
    "Catalog.API",
    "[owner]",
    "owner",
    "js",
]

SHIPPED_NAMES = [
    "GitHub Action Automation Scripts",
    "RabbitMQ Event Bus",
    "DynamoDB Session Store",
    "WebSocket JSON-RPC Server",
    "CI/CD Automation & Multi-Format Reporter",
    ".NET SDK Lifecycle & Environment Resolver",
    "Next.js Frontend",
    "Owner",
    "Basket gRPC Service",
]


class TestNaturalNames:
    @pytest.mark.parametrize("name", SHIPPED_IDENTIFIERS)
    def test_an_identifier_is_not_a_name(self, name):
        assert not is_natural_name(name)

    @pytest.mark.parametrize("name", SHIPPED_NAMES)
    def test_natural_text_is(self, name):
        assert is_natural_name(name)

    def test_a_re_cased_identifier_directory_is_not_a_name(self):
        paths = identifier_path_names(["billing_jobs/handler.py", "owner/Owner.java", "src/EventBus/Bus.cs"])

        assert not is_natural_name("Billing Jobs", paths)
        assert not is_natural_name("Event Bus", paths)
        assert is_natural_name("Owner", paths)
        assert is_natural_name("Invoice Generation Jobs", paths)


class TestHumanize:
    @pytest.mark.parametrize(
        ("name", "words"),
        [
            ("billing_jobs", "Billing Jobs"),
            ("monitoring_and_telemetry", "Monitoring and Telemetry"),
            ("order-store", "Order Store"),
            ("PetTypeRepository", "Pet Type Repository"),
            ("Ordering.API", "Ordering API"),
            ("owner", "Owner"),
            ("Loose files in src.main.java.org.springframework.samples.petclinic", "Loose Files in Petclinic"),
            ("GitHub Action Automation Scripts", "GitHub Action Automation Scripts"),
            ("Next.js Frontend", "Next.js Frontend"),
        ],
    )
    def test_writes_an_identifier_as_words_and_leaves_text_alone(self, name, words):
        assert humanize(name) == words
