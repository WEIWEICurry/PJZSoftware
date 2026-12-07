export function isShareOnlyReinvestment(trade: {
  action: string;
  gross_fen: string;
}) {
  return trade.action === "reinvest" && trade.gross_fen === "0";
}
