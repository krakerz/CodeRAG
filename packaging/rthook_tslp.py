"""Point tree-sitter-language-pack at the grammars bundled in the app; no download at runtime."""

import os
import sys

os.environ["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] = os.path.join(sys._MEIPASS, "tslp")
