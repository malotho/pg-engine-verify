#!/usr/bin/env python3
"""Unit tests for 03_sqlancer_fuzz PostgreSQL DDL escaping and pgjdbc TLS config."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner


class TestSqlancerRunnerHelpers(unittest.TestCase):
    def test_role_ddl_escapes_quotes_without_bind_placeholders(self):
        pw = "p'w$1\\test"
        stmts = runner.build_role_ddl(
            role_name="sqlancer",
            role_pw=pw,
            table_am="naati",
            role_exists=True,
            is_superuser=True,
        )
        rendered = [s.as_string(None) for s in stmts]
        self.assertEqual(len(rendered), 2)
        self.assertIn('ALTER ROLE "sqlancer" LOGIN SUPERUSER PASSWORD ', rendered[0])
        self.assertNotIn("%s", rendered[0])
        # Password literal itself contains "$1", so strip the escaped literal before asserting no bare $1 param
        without_pw = rendered[0].split("PASSWORD ", 1)[0]
        self.assertNotIn("$1", without_pw)
        self.assertIn("p''w$1", rendered[0])
        self.assertIn('ALTER ROLE "sqlancer" SET default_table_access_method = ', rendered[1])
        self.assertIn("'naati'", rendered[1])

        stmts_non_super = runner.build_role_ddl(
            role_name="sqlancer",
            role_pw="simplepw",
            table_am="naati",
            role_exists=False,
            is_superuser=False,
        )
        rendered_ns = [s.as_string(None) for s in stmts_non_super]
        self.assertIn('CREATE ROLE "sqlancer" LOGIN CREATEDB PASSWORD ', rendered_ns[0])
        self.assertNotIn("SUPERUSER", rendered_ns[0])

    def test_driverconfig_written_for_require_and_rootcert(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = runner.write_pgjdbc_driverconfig(
                tmp,
                {"PGSSLMODE": "require", "PGSSLROOTCERT": "/etc/ssl/certs/ca.crt"},
            )
            self.assertEqual(
                cfg_path,
                os.path.join(tmp, "org", "postgresql", "driverconfig.properties"),
            )
            assert cfg_path is not None
            with open(cfg_path, "r", encoding="utf-8") as f:
                body = f.read()
            self.assertIn("sslmode=require\n", body)
            self.assertIn("sslrootcert=/etc/ssl/certs/ca.crt\n", body)

    def test_driverconfig_skipped_when_disabled_or_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(runner.write_pgjdbc_driverconfig(tmp, {}))
            self.assertIsNone(runner.write_pgjdbc_driverconfig(tmp, {"PGSSLMODE": "disable"}))
            self.assertFalse(
                os.path.exists(os.path.join(tmp, "org", "postgresql", "driverconfig.properties"))
            )

    def test_java_cmd_avoids_upstream_log_each_select_assertion_and_matches_num_tries_to_threads(self):
        cmd = runner.build_sqlancer_java_cmd(
            java_bin="/usr/bin/java",
            effective_cp="/tmp/work:/opt/sqlancer.jar",
            hosts_file="/tmp/work/jdk_sni.hosts",
            threads=4,
            timeout_sec=30,
            role_name="sqlancer",
            role_pw="secret",
            host="pg-soak.soak.db.10.0.2.15.sslip.io",
            port="15432",
            oracle="QUERY_PARTITIONING",
        )
        # Upstream GlobalState.executePrologue() unconditionally calls MainOptions.logExecutionTime(),
        # which unconditionally throws AssertionError whenever --log-each-select=false (even if --log-execution-time=false).
        self.assertNotIn("--log-each-select", cmd)
        self.assertIn("--log-execution-time", cmd)
        let_idx = cmd.index("--log-execution-time")
        self.assertEqual(cmd[let_idx + 1], "false")
        # Upstream Main.java:707 submits --num-tries worker tasks to the --num-threads pool (each breaking on 1st error);
        # --num-tries must match max(1, threads) so all threads run concurrently without queuing 1M tasks.
        nt_idx = cmd.index("--num-tries")
        self.assertEqual(cmd[nt_idx + 1], "4")
        cp_idx = cmd.index("-cp")
        self.assertEqual(cmd[cp_idx + 1], "/tmp/work:/opt/sqlancer.jar")
        self.assertIn("-Djdk.net.hosts.file=/tmp/work/jdk_sni.hosts", cmd)


if __name__ == "__main__":
    unittest.main()
