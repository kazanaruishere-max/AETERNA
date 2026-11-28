# ADR-031 — Fincept MCP Research-Only Boundary

Status: ACCEPTED
Approved by: Human Operator
Decision date: 2026-11-26
Scope: Developer/research tooling boundary. Tidak ada runtime code, production dependency, atau order path yang diubah oleh ADR ini.

---

## 1. Context

Operator menilai FinceptTerminal lebih nyaman sebagai alat riset market. AETERNA tetap menjadi sistem inti dengan E2E sendiri:

```text
BOOT → FAST GATE → ANALYSIS LOOP → DECISION ROUTER → JOURNAL
```

Fincept memiliki cakupan UI/data/agent yang luas, tetapi juga membawa risiko:

- AGPL-3.0 copyleft;
- LLM agent path;
- Alpha Arena `2%` risk dan `20x` leverage;
- broker bridge pihak ketiga;
- data connector yang tidak terverifikasi point-in-time;
- tidak ada contract spec Exness XAUUSD yang bisa dipakai AETERNA.

## 2. Decision

Fincept MCP boleh dipakai **hanya** sebagai alat bantu `aeterna-research` saat riset memerlukan alat riset tambahan.

Fincept MCP **dilarang** dipakai sebagai:

```text
production data feed
runtime dependency
decision input
risk gate input
sizing input
execution bridge
signal generator
source of truth
```

## 3. Allowed Use

Fincept MCP boleh dipakai hanya jika semua kondisi ini terpenuhi:

1. Dipanggil dari harness/developer tooling, bukan dari runtime AETERNA.
2. Dipakai oleh `aeterna-research` atau operator manusia untuk riset offline.
3. Tidak ada kredensial broker, API key, account ID, ticket, server, atau data pribadi yang ditulis ke repo.
4. Tidak ada kode Fincept yang disalin ke AETERNA.
5. Semua output Fincept diberi label:
   ```text
   EVIDENCE | HYPOTHESIS | ASSUMPTION | UNVERIFIED | CONTRADICTED
   ```
6. Output Fincept tidak masuk langsung ke:
   ```text
   engine/runtime/
   engine/risk_gate/
   engine/state_machine/
   engine/shared/db/
   decision router
   virtual tracker
   execution path
   ```
7. Jika output dipakai untuk desain, harus diverifikasi ulang lewat sumber primer atau read-only venue verification.
8. Tidak ada klaim performa, sinyal beli/jual, lot, equity, atau hasil backtest Fincept yang dipakai sebagai bukti AETERNA.

## 4. Forbidden Use

Dilarang keras:

```text
copy kode Fincept ke repo AETERNA
vendor dependency Fincept di requirements/pyproject
menjalankan Fincept MCP sebagai daemon produksi
menghubungkan Fincept MCP ke risk gate AETERNA
memakai LLM agent Fincept untuk entry/sizing/eksekusi
mengirim kredensial broker produksi ke Fincept/MetaAPI/TickerAll
mengklaim AETERNA = Fincept wrapper
mengklaim hasil riset Fincept sebagai hasil backtest AETERNA
```

## 5. Rationale

- Fincept lebih luas sebagai alat riset, tetapi AETERNA tidak boleh menukar auditabilitas dengan kelengkapan UI.
- AGPL dan LLM/order path Fincept bertabrakan dengan kontrol distribusi dan zero-LLM AETERNA.
- Data Fincept belum terverifikasi untuk Exness XAUUSD contract spec, spread, slippage, dan point-in-time.
- AETERNA sudah punya E2E sendiri; Fincept hanya boleh membantu riset, bukan menggantikan core.

## 6. Consequences

- `aeterna-research` boleh membuat research brief dari Fincept selama evidence label jujur.
- Setiap brief harus punya `aeterna_relevance` block.
- Task lanjutan apa pun yang menyentuh Fincept harus docs/research-only.
- Runtime AETERNA tetap harus terverifikasi dari sumber resmi/venue.
- Legal review tetap wajib sebelum monetisasi/publikasi produk.

## 7. Verification

Ambang kepatuhan:

```powershell
rg -n "fincept" engine/ instruments/ engine/runtime/ engine/risk_gate/ engine/state_machine/ scripts/
```

Expected:

```text
0 hits
```

Jika ada hits, ADR ini melanggar dan perubahan harus ditolak.

---

## 8. Non-Authorization

ADR ini bukan:

```text
task packet
runtime approval
vendor approval
legal opinion
signal-vending approval
live order approval
```

Dokumen ini hanya menetapkan boundary pemakaian Fincept MCP sebagai alat riset offline.
