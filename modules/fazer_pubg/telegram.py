from core.fazer_panel import TopupPanel
from .service import pubg


panel = TopupPanel(pubg, "🎮 PUBG Mobile UC", 180)
router = panel.router
register_command = panel.register_command
