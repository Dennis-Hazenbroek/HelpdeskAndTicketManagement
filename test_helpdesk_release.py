#! /usr/bin/env python3
import importlib.util, tempfile, pathlib, unittest, os, json, contextlib, io
from unittest.mock import patch, Mock
from datetime import date

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

HERE = pathlib.Path(__file__).resolve().parent
g = load("gui", HERE / "ITHelpdeskandTicketManagementSystem_GUI_v1_1.py")
c = load("cli", HERE / "ITHelpdeskandTicketManagementSystem_v1_1.py")
class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = pathlib.Path(self.temp.name)/"TicketManagement.json"
        self.s = g.Store(self.path)
    def act(self, name, fn, access="write"):
        return self.s.commit(name, fn, access)
    def contacts(self):
        self.act("customer",lambda: self.s.person("customers",dict(firstName="Jane",lastName="Doe",phone="+44 123456789",email="jane@example.test")))
        self.act("technician",lambda: self.s.person("technicians",dict(firstName="John",lastName="Doe",phoneNumber="01234567890",email="john@example.test")))
        return self.s.data["customers"][0]["CustID"], self.s.data["technicians"][0]["TechID"]
    def ticket(self):
        cust, tech = self.contacts()
        _, identity = self.act("ticket",lambda: self.s.ticket(dict(CustID=cust,issueDescription="Computer not starting",priority="High",category="Hardware")))
        return identity,tech
    def test_workflow_compatible(self):
        t,tech=self.ticket()
        with self.assertRaises(g.UserError): self.act("start",lambda: self.s.transition(t,"start"))
        self.act("assign",lambda:self.s.assign(t,tech))
        self.act("start",lambda:self.s.transition(t,"start"))
        self.act("work",lambda:self.s.work_log(t,dict(TechID=tech,description="Checked system",date=date.today().isoformat())))
        self.act("resolve",lambda:self.s.work_log(t,dict(TechID=tech,description="Fixed system",date=date.today().isoformat()),True))
        self.act("close",lambda:self.s.transition(t,"close"))
        self.act("reopen",lambda:self.s.transition(t,"reopen","Recurring issue"))
        row = c.load_data(self.path)["tickets"][0]
        self.assertEqual(row["status"],"Assigned")
        self.assertIsNotNone(row["first_response_at"])
        self.assertIsNone(row["resolved_at"])
        self.assertGreaterEqual(len(row["history"]),7)
        self.assertEqual(len(c.load_data(self.path)["work_logs"]),2)
        with self.assertRaises(g.UserError): self.act("delete",lambda:self.s.delete_person("technicians",tech),"admin")
        self.assertTrue(list(g.backup_dir(self.path).glob("*.json")))
    def test_legacy_compatibility(self):
        d=c.default_data()
        d["customers"].append(dict(CustID="42",firstName="Old",lastName="Customer",phone="01234567890",email="old@example.test"))
        d["helpdesk"].append({"ID":"99","Problem Description":"Legacy issue","Date of Ticket":"2022-01-01"})
        c.save_data(d,self.path)
        self.s=g.Store(self.path)
        self.act("legacy",lambda:self.s.link_legacy(0,dict(CustID="42",priority="Medium",category="Other")))
        saved=c.load_data(self.path)
        self.assertEqual(saved["helpdesk"][0]["migrated_ticket_id"],saved["tickets"][0]["TicketID"])
        self.assertIsNone(saved["tickets"][0]["created_at"])
    def test_assets_maintenance_reports(self):
        self.ticket()
        self.act("asset",lambda:self.s.asset("hardware_inventory",{"Name":"PC","Description":"Testing","Date Added":"2026-01-01"}))
        self.act("software",lambda:self.s.asset("software_inventory",{"Name":"OS","Description":"Testing","Date Added":"2026-01-01"}))
        self.act("maintenance",lambda:self.s.maintenance({"Scheduled Maintenance":"Update","Date of Maintenance":"2026-01-01"}))
        mid=self.s.data["scheduled_maintenance"][0]["ID"]
        self.act("complete",lambda:self.s.complete(mid,"Done"))
        with self.assertRaises(g.UserError): self.act("edit",lambda:self.s.maintenance({"Scheduled Maintenance":"Changed","Date of Maintenance":"2026-01-01"},mid))
        for report in ("Resolution report","Technician activity","SLA report","Ticket workload and response"):
            fields,rows,summary=g.report_data(self.s.data,report)
            self.assertTrue(fields and summary)
            dest=self.path.parent/(report+".csv")
            g.export_csv(dest,fields,rows)
            self.assertTrue(dest.is_file())
            with self.assertRaises(g.UserError): g.export_csv(dest,fields,rows)
    def test_permissions_and_backup_restore(self):
        cust,tech=self.contacts()
        self.act("admin",lambda:self.s.new_user(dict(username="admin",role="admin",password="password1234",confirm="password1234")),"admin")
        self.act("viewer",lambda:self.s.new_user(dict(username="view",role="viewer",password="password5678",confirm="password5678")),"admin")
        backup=g.make_backup(self.path)
        self.assertTrue(self.s.login("view","password5678"))
        with self.assertRaises(g.UserError):
            self.act("denied",lambda: self.s.delete_person("customers",cust),"admin")
        with self.assertRaises(g.UserError):
            self.act("denied",lambda: self.s.ticket(dict(CustID=cust,issueDescription="x",priority="Low",category="Other")))
        self.assertTrue(self.s.login("admin","password1234"))
        self.act("ticket",lambda:self.s.ticket(dict(CustID=cust,issueDescription="x",priority="Low",category="Other")))
        high=self.s.data["counters"]["tickets"]
        self.act("restore",lambda:self.s.restore(backup),"admin")
        self.assertEqual(self.s.data["counters"]["tickets"],high)
        self.assertEqual(len(self.s.data["users"]),2)
        self.assertEqual(len(self.s.data["tickets"]),0)
        self.assertTrue(c.Helpdesk(self.path).find_user("admin"))
    def test_atomic_rollback(self):
        cust,tech=self.contacts()
        before=self.path.read_bytes()
        with patch.object(g,"save_data",side_effect=g.DataError("simulated")):
            with self.assertRaises(g.DataError):
                self.act("delete",lambda:self.s.delete_person("customers",cust),"admin")
        self.assertEqual(self.path.read_bytes(),before)
        self.assertIsNotNone(g.find(self.s.data,"customers",cust))
    def test_email_history(self):
        t, tech = self.ticket()
        recipient, subject, body = self.s.email_preview(t)
        self.assertEqual(recipient, "jane@example.test")
        self.assertIn(t, subject)
        self.act("Email log",lambda:self.s.record_email(t))
        self.assertIn("accepted",self.s.data["tickets"][0]["history"][-1]["event"])
    def test_cli_email_confirmation(self):
        t, tech = self.ticket()
        app = c.Helpdesk(self.path)
        ticket = c.find(app.data, "tickets", t)
        settings = {"host": "smtp.example.test", "port": 587, "mode": "starttls",
                    "sender": "helpdesk@example.test", "username": "helpdesk@example.test",
                    "password_source": "environment", "enabled": True}
        config = ("smtp.example.test", 587, "starttls", "helpdesk@example.test", "helpdesk@example.test", "mock-only")
        with patch.object(c, "smtp_settings", return_value=settings), patch.object(c, "smtp_config", return_value=config) as credentials, patch.object(c, "send_email") as send, contextlib.redirect_stdout(io.StringIO()):
            with patch.object(c, "confirm", return_value=False):
                self.assertEqual("Email cancelled.", app.notify(ticket))
                credentials.assert_not_called()
                send.assert_not_called()
            with patch.object(c, "confirm", return_value=True):
                app.notify(ticket)
                credentials.assert_called_once_with(settings)
                send.assert_called_once()
                self.assertIn("accepted", ticket["history"][-1]["event"])
    def test_reject_bad_dates_contact_data(self):
        with self.assertRaises(g.UserError): self.act("customer",lambda:self.s.person("customers",dict(firstName="A",lastName="B",phone="abc",email="bogus")))
        self.assertFalse(self.s.data["customers"])
        with self.assertRaises(g.UserError): self.act("asset",lambda:self.s.asset("hardware_inventory",{"Name":"PC","Description":"Testing","Date Added":"2026-02-30"}))
        self.assertFalse(self.s.data["hardware_inventory"])
    def test_session_lock(self):
        with g.session_lock(self.path):
            with self.assertRaises(c.DataError):
                with c.session_lock(self.path):
                    pass

class SMTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = pathlib.Path(self.temp.name) / "helpdesk_smtp.json"
        self.values = {"enabled": True, "host": "smtp.example.test", "port": "",
                       "mode": "starttls", "sender": "helpdesk@example.test",
                       "username": "agent@example.test", "password_source": "keyring"}
        for mod in (g, c):
            patcher = patch.object(mod, "SMTP_FILE", self.config)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_disabled_and_shared_settings(self):
        for mod in (g, c):
            with patch.object(mod.subprocess, "run") as lookup:
                self.assertIsNone(mod.smtp_config())
                lookup.assert_not_called()
        self.assertFalse(self.config.exists())
        c.save_smtp_settings(self.values)
        self.assertEqual(g.local_smtp_settings(), c.local_smtp_settings())
        self.assertEqual(g.smtp_settings()["port"], 587)
        g.save_smtp_settings(dict(self.values, mode="ssl"))
        self.assertEqual(c.smtp_settings()["port"], 465)
        g.save_smtp_settings(dict(self.values, enabled=False))
        self.assertIsNone(c.smtp_settings())
        self.assertIsNone(g.smtp_settings())
        self.assertNotIn("password", json.loads(self.config.read_text()))
        if os.name != "nt":
            self.assertEqual(self.config.stat().st_mode & 0o077, 0)

    def test_scoped_keyring(self):
        c.save_smtp_settings(self.values)
        for mod in (g, c):
            with patch.object(mod.subprocess, "run", return_value=Mock(returncode=0, stdout="mock-keyring-secret\n")) as lookup:
                cfg = mod.smtp_config()
                self.assertEqual(cfg[-1], "mock-keyring-secret")
                self.assertEqual(lookup.call_args.args[0], ["secret-tool", "lookup", "application", "it-helpdesk",
                    "smtp-host", self.values["host"], "smtp-user", self.values["username"]])
                self.assertNotIn("HELPDESK_SMTP_PASSWORD", lookup.call_args.kwargs["env"])
            with patch.object(mod.subprocess, "run", return_value=Mock(returncode=1, stdout="")) as lookup:
                with self.assertRaises(mod.UserError):
                    mod.smtp_config()
                self.assertEqual(lookup.call_count, 1)
        self.assertNotIn("mock-keyring-secret", self.config.read_text())

    def test_environment_only_and_override(self):
        env = {"HELPDESK_SMTP_HOST":"smtp.example.test", "HELPDESK_SMTP_FROM":"a@example.test",
               "HELPDESK_SMTP_USER":"a@example.test", "HELPDESK_SMTP_PASSWORD":"mock-env-secret"}
        with patch.dict(os.environ, env):
            for mod in (g,c):
                with patch.object(mod.subprocess, "run") as lookup:
                    self.assertEqual(mod.smtp_config()[-1], "mock-env-secret")
                    lookup.assert_not_called()
        c.save_smtp_settings(dict(self.values, enabled=False))
        with patch.dict(os.environ, env):
            self.assertIsNone(g.smtp_settings())
        with patch.dict(os.environ, dict(env, HELPDESK_SMTP_ENABLED="true", HELPDESK_SMTP_PASSWORD_SOURCE="environment",
                                        HELPDESK_SMTP_PORT="465", HELPDESK_SMTP_MODE="ssl")):
            cfg = g.smtp_config()
            self.assertEqual(cfg[1:3], (465, "ssl"))
            self.assertEqual(cfg[-1], "mock-env-secret")
        self.assertNotIn("mock-env-secret", self.config.read_text())
        with patch.dict(os.environ, {"HELPDESK_SMTP_ENABLED":"true", "HELPDESK_SMTP_PASSWORD_SOURCE":"environment"}):
            with self.assertRaises(g.UserError):
                g.smtp_config()

    def test_no_auth_and_invalid_settings(self):
        g.save_smtp_settings(dict(self.values, username="", password_source="none"))
        self.assertEqual(c.smtp_config()[-2:], (None, None))
        for mod in (g, c):
            for invalid in ({"password":"secret"}, {"host":"https://smtp.example.test"},
                            {"port":True}, {"port":0}, {"port":"65536"}, {"port":"²"},
                            {"mode":"plain"}, {"password_source":"plain"}, {"enabled":"maybe"},
                            {"sender":"bad"}, {"username":""}):
                with self.subTest(module=mod.__name__, invalid=invalid.keys()), self.assertRaises(mod.UserError):
                    mod.save_smtp_settings(dict(self.values, **invalid))
            before = self.config.read_bytes()
            with self.assertRaises(mod.UserError):
                mod.save_smtp_settings(dict(self.values, password="mock-forbidden-secret"))
            self.assertEqual(self.config.read_bytes(), before)
        self.config.write_text("{ malformed")
        for mod in (g,c):
            with self.assertRaises(mod.UserError):
                mod.smtp_settings()
        self.config.write_text(json.dumps(dict(self.values, password="mock-forbidden-secret")))
        for mod in (g,c):
            with self.assertRaises(mod.UserError) as exc:
                mod.smtp_settings()
            self.assertNotIn("mock-forbidden-secret", str(exc.exception))

    def test_tls_transport(self):
        for mod in (g,c):
            for mode, port in (("starttls",587), ("ssl",465)):
                with self.subTest(module=mod.__name__, mode=mode):
                    cfg=("smtp.example.test",port,mode,"helpdesk@example.test","user","fake-test-password")
                    with patch.object(mod.smtplib, "SMTP") as plain, patch.object(mod.smtplib,"SMTP_SSL") as secure:
                        smtp = (plain if mode=="starttls" else secure).return_value.__enter__.return_value
                        mod.send_email(cfg, "customer@example.test", "Status", "Update")
                        smtp.login.assert_called_once_with("user", "fake-test-password")
                        smtp.send_message.assert_called_once()
                        if mode == "starttls":
                            smtp.starttls.assert_called_once()
                            secure.assert_not_called()
                        else:
                            smtp.starttls.assert_not_called()
                            plain.assert_not_called()

    def test_configuration_admin_interfaces(self):
        # Verify CLI menu operation without terminal input and GUI form submit
        # callbacks without needing a graphical display.
        temp_data = pathlib.Path(self.temp.name) / "TicketManagement.json"
        app = c.Helpdesk(temp_data)
        app.role = "viewer"
        with self.assertRaises(c.UserError):
            app.configure_smtp()
        app.role = "admin"
        with patch.object(c, "select_option", side_effect=["Enabled", "starttls", "keyring"]), \
             patch.object(c, "required", side_effect=["smtp.example.test", "auto", "helpdesk@example.test", "agent@example.test"]), \
             patch.object(c, "confirm", return_value=True), contextlib.redirect_stdout(io.StringIO()):
            app.configure_smtp()
        self.assertEqual(g.local_smtp_settings()["host"], "smtp.example.test")
        ui = g.App.__new__(g.App)
        ui.store = Mock()
        ui.store.allowed.return_value = False
        with self.assertRaises(g.UserError):
            ui.configure_smtp()
        ui.store.allowed.return_value=True
        ui.root=Mock()
        ui.status=Mock()
        def fake_form(parent, title, fields, submit, note):
            result=submit(dict(self.values, enabled="Enabled", mode="ssl", port=""))
            return Mock(result=result)
        with patch.object(g, "Form", side_effect=fake_form):
            ui.configure_smtp()
        self.assertEqual(c.smtp_settings()["port"], 465)
        ui.status.set.assert_called_once()




class LayoutTests(unittest.TestCase):
    def test_column_minimum_respects_heading_and_data(self):
        heading_measure = lambda text: len(text) * 16
        cell_measure = lambda text: len(text) * 12
        self.assertEqual(g.column_minimum(74, "Priority", ["Low", "Medium"],
                                          heading_measure, cell_measure), 152)
        self.assertEqual(g.column_minimum(100, "Created", ["2026-12-30"],
                                          heading_measure, cell_measure), 144)

    def test_column_minimum_preserves_baseline_and_caps_long_text(self):
        measure = lambda text: len(text) * 10
        self.assertEqual(g.column_minimum(260, "Issue", ["Short"], measure, measure), 260)
        self.assertEqual(g.column_minimum(260, "Issue", ["x" * 10000], measure, measure), 520)
        self.assertEqual(g.display_cell(None), "")
        self.assertEqual(g.display_cell("one\ntwo"), "one ⏎ two")

    def test_table_measures_each_column_and_allows_stretch(self):
        table = Mock()
        table.columns = [("id", "Ticket ID", 125), ("priority", "Priority", 74)]
        table.heading_font.measure.side_effect = lambda text: len(text) * 16
        table.cell_font.measure.side_effect = lambda text: len(text) * 12
        g.Table.fit_columns(table, [["TKT-000001", "Medium"]])
        table.tree.column.assert_any_call("id", width=168, minwidth=168, stretch=True)
        table.tree.column.assert_any_call("priority", width=152, minwidth=152, stretch=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
