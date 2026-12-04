from looker_loader.cli import Cli


def test_cli(monkeypatch):
    """The CLI loads the recipe from a folder"""
    monkeypatch.setattr("sys.argv", ["looker_loader"])
    cli = Cli()
    cli._load_recipe("tests/fixtures/basic")
    assert cli.recipe is not None
