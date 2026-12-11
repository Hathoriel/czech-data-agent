# ČSÚ DataStat for slices, whole CSVs for everything else

ČSÚ publishes its open data twice: as whole-table CSVs listed in the catalog (OBY02F holds 2.2 million rows) and through the DataStat API, which cuts a slice (some territories, years, indicators) on the server and answers in about a second. A question about one place used to mean downloading and loading the whole table first, which on a cold server ran past an assistant's patience ("the first query timed out").

`csu_dataset` and `csu_query` call DataStat directly. They are not a general HTTP tool: the host is fixed (data.csu.gov.cz), the dataset code and every filter key are checked against the dataset's own dimensions before the request, values must be plain codes, and lists go as literal commas because DataStat does not read `%2C`. Search results and dataset details carry `csu_code` when a ČSÚ distribution URL names one, so an assistant can choose between the slice and the whole table.

Whole tables stay: DataStat refuses synchronous answers past roughly 60 000 rows, and `area_report` is still built from the CSVs once a night, then extended with ÚAP statistics (REGUAP: unemployment, municipal budgets, housing, land use) and election turnout (VOLPS03), with per-head figures derived so that a town compares with its region and Czechia.

Other Czech servers (ARES, Hlídač státu, e-Sbírka) are not called from here. Their availability is outside this project's control, and an MCP client can connect them next to this one; results carry the publisher's IČO and places their ČSÚ, NUTS and RÚIAN codes so that an assistant can pass them on.
