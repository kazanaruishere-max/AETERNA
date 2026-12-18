//+------------------------------------------------------------------+
//|                                           AeternaInternalEA.mq5  |
//|         AETERNA Internal Execution Bridge EA (50k / Demo Track)  |
//|                        Copyright 2026, AETERNA Quant Project     |
//+------------------------------------------------------------------+
#property copyright "Copyright 2026, AETERNA Quant Project"
#property link      "https://aeterna-quant.internal"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>
#include "..\AeternaEA\Include\Invariants.mqh"
#include "..\AeternaEA\Include\CalendarFilter.mqh"

input group "=== AETERNA INTERNAL BRIDGE ==="
input string InpSignalQueueFile = "aeterna_signal_queue.json"; // In FILE_COMMON
input string InpAckFile         = "aeterna_exec_ack.json";     // In FILE_COMMON
input ulong  InpMagicNumber     = MAGIC_AETERNA_HYBRID;
input int    InpMaxSlippagePts  = 30;
input bool   InpDryRun          = true;                        // Safe default: dry-run until demo verified

CTrade          g_trade;
CCalendarFilter g_calendar(true);
string          g_last_signal_id = "";

int OnInit()
{
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaxSlippagePts);
   g_trade.SetTypeFilling(ORDER_FILLING_IOC);
   g_calendar.Init();
   int loaded = g_calendar.LoadFromMql5Calendar(72);
   PrintFormat("[AETERNA-INTERNAL] Bridge initialized. Symbol=%s DryRun=%s CalEvents=%d",
               _Symbol, InpDryRun ? "true" : "false", loaded);
   return(INIT_SUCCEEDED);
}

void OnDeinit(const int reason)
{
   PrintFormat("[AETERNA-INTERNAL] Bridge stopped. Reason=%d", reason);
}

bool ExtractJsonString(const string json, const string key, string &out_val)
{
   string pattern = "\"" + key + "\":\"";
   int p = StringFind(json, pattern);
   if(p < 0) return false;
   int start = p + StringLen(pattern);
   int end = StringFind(json, "\"", start);
   if(end < 0) return false;
   out_val = StringSubstr(json, start, end - start);
   return true;
}

bool ExtractJsonDouble(const string json, const string key, double &out_val)
{
   string pattern = "\"" + key + "\":";
   int p = StringFind(json, pattern);
   if(p < 0) return false;
   int start = p + StringLen(pattern);
   int end1 = StringFind(json, ",", start);
   int end2 = StringFind(json, "}", start);
   int end = (end1 >= 0 && (end2 < 0 || end1 < end2)) ? end1 : end2;
   if(end < 0) return false;
   out_val = StringToDouble(StringSubstr(json, start, end - start));
   return true;
}

void WriteAck(const string signal_id, const string status, const ulong ticket)
{
   int h = FileOpen(InpAckFile, FILE_WRITE | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(h == INVALID_HANDLE) return;
   string line = StringFormat("{\"signal_id\":\"%s\",\"status\":\"%s\",\"ticket\":%I64u,\"ts_gmt\":%I64d}",
                              signal_id, status, ticket, (long)TimeGMT());
   FileWriteString(h, line);
   FileClose(h);
}

void OnTick()
{
   if(!FileIsExist(InpSignalQueueFile, FILE_COMMON)) return;
   int h = FileOpen(InpSignalQueueFile, FILE_READ | FILE_TXT | FILE_COMMON | FILE_ANSI);
   if(h == INVALID_HANDLE) return;
   string payload = FileReadString(h);
   FileClose(h);

   string sig_id = "", sym = "", dir = "";
   double lot = 0.0, sl = 0.0, tp = 0.0;
   if(!ExtractJsonString(payload, "signal_id", sig_id) ||
      !ExtractJsonString(payload, "symbol", sym) ||
      !ExtractJsonString(payload, "direction", dir) ||
      !ExtractJsonDouble(payload, "lot_size", lot) ||
      !ExtractJsonDouble(payload, "sl_price", sl) ||
      !ExtractJsonDouble(payload, "tp_price", tp))
      return;

   if(sig_id == "" || sig_id == g_last_signal_id || sym != _Symbol) return;
   if(g_calendar.IsInThe5ersNewsWindow(TimeGMT(), THE5ERS_NEWS_BUFFER_SEC))
   {
      g_last_signal_id = sig_id;
      WriteAck(sig_id, "BLOCKED_NEWS_WINDOW", 0);
      return;
   }
   if(PositionsTotal() >= MAX_CONCURRENT_POSITIONS || lot < 0.01 || sl <= 0.0 || tp <= 0.0)
   {
      g_last_signal_id = sig_id;
      WriteAck(sig_id, "BLOCKED_INVARIANT", 0);
      return;
   }

   g_last_signal_id = sig_id;
   if(InpDryRun)
   {
      WriteAck(sig_id, "DRY_RUN_ACK", 0);
      return;
   }

   bool ok = false;
   if(dir == "BUY")
      ok = g_trade.Buy(lot, _Symbol, 0.0, sl, tp, "AETERNA-INT-" + sig_id);
   else if(dir == "SELL")
      ok = g_trade.Sell(lot, _Symbol, 0.0, sl, tp, "AETERNA-INT-" + sig_id);

   WriteAck(sig_id, ok ? "EXECUTED" : "BROKER_ERROR", ok ? g_trade.ResultOrder() : 0);
}
