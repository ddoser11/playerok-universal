from core.fazer_panel import TopupPanel
from .service import mlbb


panel = TopupPanel(mlbb, "💎 Mobile Legends RU", 55)
router = panel.router
register_command = panel.register_command
