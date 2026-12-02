"""
Persistent Live DataModel Action Dispatcher (`EplanMcp_LiveDispatch_v1`).

Registers ONE strict C# 5 [DeclareAction] script per EPLAN session (outside
AppData) and routes high-frequency read-only live queries through JSON
request/response files, eliminating per-call ExecuteScript C# compilation
overhead while preserving 100% schema compatibility and zero EPLAN object
retention between calls.

Automatic fallback: returns None if EPLAN_MCP_LIVE_DISPATCH=0 or if EPLAN
cannot register/execute the persistent action, letting callers seamlessly fall
back to per-call _execute_script(...).
"""

import json
import os
import threading
import uuid

from cs_json import prepare_script
from eplan_connection import TYPED_FAILURES, carry_hang_note, logger
from ._base import _get_connected_manager
from . import target

_ACTION_NAME = "EplanMcp_LiveDispatch_v1"
_dispatch_lock = threading.Lock()
_dispatch_pid = None
_dispatch_disabled = False


def _live_dispatch_enabled() -> bool:
    return os.environ.get("EPLAN_MCP_LIVE_DISPATCH", "1").strip().lower() not in (
        "0", "false", "no", "off"
    )


def _live_base_dir() -> str:
    runs_dir = os.environ.get("EPLAN_MCP_RUNS_DIR")
    if runs_dir:
        return os.path.dirname(os.path.abspath(runs_dir))
    return os.path.join(os.path.expanduser("~"), ".eplan-mcp")


_DISPATCH_CS = r'''using System;
using System.IO;
using System.Text;
using System.Reflection;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Text.RegularExpressions;
using Eplan.EplApi.Base;
using Eplan.EplApi.Scripting;

public class EplanMcpLiveDispatchV1
{
    // CLR metadata caches ONLY (Type/PropertyInfo/MethodInfo).
    // Never cache EPLAN DataModel object instances across calls.
    static readonly object _metaLock = new object();
    static Assembly[] _asms;
    static readonly Dictionary<string, Type> _typeCache = new Dictionary<string, Type>(StringComparer.Ordinal);
    static readonly Dictionary<string, PropertyInfo> _propCache = new Dictionary<string, PropertyInfo>(StringComparer.Ordinal);
    static readonly Dictionary<string, PropertyInfo> _walkCache = new Dictionary<string, PropertyInfo>(StringComparer.Ordinal);
    static readonly Dictionary<string, MethodInfo> _methodCache = new Dictionary<string, MethodInfo>(StringComparer.Ordinal);

    [DeclareAction("EplanMcp_LiveDispatch_v1")]
    public void Run(string reqPath, string resPath)
    {
        Dictionary<string, object> results = new Dictionary<string, object>();
        Type lsType = null;
        object lockStep = null;
        try
        {
            string reqJson = File.ReadAllText(reqPath, Encoding.UTF8);
            Dictionary<string, object> req = MiniJson.Parse(reqJson) as Dictionary<string, object>;
            if (req == null) throw new Exception("Invalid live dispatch request JSON.");

            string op = StrArg(req, "op", "");
            string targetProj = StrArg(req, "target_project", "");
            string overrideProj = StrArg(req, "project", "");

            lsType = FindType("Eplan.EplApi.DataModel.LockingStep");
            lockStep = Activator.CreateInstance(lsType);

            object project = ResolveProject(targetProj);
            if (targetProj.Length > 0)
            {
                MethodInfo lockObj = MethodByShape(project.GetType(), "LockObject", new string[] { }, false);
                if (lockObj != null) { try { lockObj.Invoke(project, null); } catch { } }
            }
            if (!string.IsNullOrEmpty(overrideProj))
            {
                project = PickProject(project, overrideProj);
            }

            results["project"] = PropText(project, "ProjectName");

            if (op == "query_pages") ExecQueryPages(project, req, results);
            else if (op == "query_functions") ExecQueryFunctions(project, req, results);
            else if (op == "read_page") ExecReadPage(project, req, results, targetProj);
            else if (op == "read_connections") ExecReadConnections(project, req, results);
            else if (op == "objects_read") ExecObjectsRead(project, req, results);
            else throw new Exception("Unknown live dispatch op: " + op);
        }
        catch (Exception ex)
        {
            results["success"] = false;
            results["error"] = Flatten(ex);
        }
        finally
        {
            if (lockStep != null)
            {
                try { lsType.GetMethod("Dispose").Invoke(lockStep, null); }
                catch { }
            }
        }

        string json = Newtonsoft.Json.JsonConvert.SerializeObject(results);
        WriteAtomically(resPath, json);
    }

    static void WriteAtomically(string path, string content)
    {
        string dir = Path.GetDirectoryName(path);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        string tmp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        File.WriteAllText(tmp, content, new UTF8Encoding(false));
        if (File.Exists(path)) File.Delete(path);
        File.Move(tmp, path);
    }

    // ------------------------------------------------------------------
    // Operation handlers
    // ------------------------------------------------------------------
    static void ExecQueryPages(object project, Dictionary<string, object> req, Dictionary<string, object> results)
    {
        string contains = StrArg(req, "contains", "");
        int limit = IntArg(req, "limit", 100);
        Type finderType = FindType("Eplan.EplApi.DataModel.DMObjectsFinder");
        object finder = Activator.CreateInstance(finderType, new object[] { project });
        try
        {
            Type filterType = FindType("Eplan.EplApi.DataModel.PagesFilter");
            object filter = Activator.CreateInstance(filterType);
            MethodInfo getPages = RequireMethod(finderType, "GetPages", new string[] { filterType.Name }, false);
            IEnumerable found = (IEnumerable)getPages.Invoke(finder, new object[] { filter });

            List<Dictionary<string, object>> list = new List<Dictionary<string, object>>();
            int matched = 0;
            bool noFilter = string.IsNullOrEmpty(contains);
            foreach (object pg in found)
            {
                if (pg == null) continue;
                if (noFilter && list.Count >= limit) { matched++; continue; }
                string name = PropText(pg, "Name");
                if (!Matches(name, contains)) continue;
                matched++;
                if (list.Count < limit)
                {
                    Dictionary<string, object> d = new Dictionary<string, object>();
                    d["name"] = name == null ? "" : name;
                    string pt = PropText(pg, "PageType");
                    d["pageType"] = pt == null ? "" : pt;
                    string lm = SafeText(TryRead(pg, "LastModificator", null));
                    if (!string.IsNullOrEmpty(lm)) d["lastModifiedBy"] = lm;
                    list.Add(d);
                }
            }
            string cu = SafeText(TryRead(project, "CurrentUserName", null));
            if (!string.IsNullOrEmpty(cu)) results["currentUser"] = cu;

            results["success"] = true;
            results["matched"] = matched;
            results["returned"] = list.Count;
            results["pages"] = list;
        }
        finally
        {
            if (finder is IDisposable) { try { ((IDisposable)finder).Dispose(); } catch { } }
        }
    }

    static void ExecQueryFunctions(object project, Dictionary<string, object> req, Dictionary<string, object> results)
    {
        string contains = StrArg(req, "contains", "");
        int limit = IntArg(req, "limit", 100);
        Type finderType = FindType("Eplan.EplApi.DataModel.DMObjectsFinder");
        object finder = Activator.CreateInstance(finderType, new object[] { project });
        try
        {
            Type filterType = FindType("Eplan.EplApi.DataModel.FunctionsFilter");
            object filter = Activator.CreateInstance(filterType);
            MethodInfo getFunctions = RequireMethod(finderType, "GetFunctions", new string[] { filterType.Name }, false);
            IEnumerable found = (IEnumerable)getFunctions.Invoke(finder, new object[] { filter });

            List<Dictionary<string, object>> list = new List<Dictionary<string, object>>();
            int matched = 0;
            bool noFilter = string.IsNullOrEmpty(contains);
            foreach (object fn in found)
            {
                if (fn == null) continue;
                if (noFilter && list.Count >= limit) { matched++; continue; }
                string name = PropText(fn, "Name");
                if (!Matches(name, contains)) continue;
                matched++;
                if (list.Count < limit)
                {
                    Dictionary<string, object> d = new Dictionary<string, object>();
                    d["name"] = name == null ? "" : name;
                    list.Add(d);
                }
            }
            results["success"] = true;
            results["matched"] = matched;
            results["returned"] = list.Count;
            results["functions"] = list;
        }
        finally
        {
            if (finder is IDisposable) { try { ((IDisposable)finder).Dispose(); } catch { } }
        }
    }

    static void ExecReadPage(object project, Dictionary<string, object> req, Dictionary<string, object> results, string targetProj)
    {
        string pageName = StrArg(req, "page", "");
        int limit = IntArg(req, "limit", 200);
        bool withPins = BoolArg(req, "include_pins", true);
        string[] onlyTypes = StrListArg(req, "types");

        object page = FindPage(project, pageName, targetProj);
        Dictionary<string, object> state = ReadPage(page, limit, withPins, onlyTypes);
        foreach (KeyValuePair<string, object> kv in state) results[kv.Key] = kv.Value;
        results["handle"] = Handle(page);
    }

    static void ExecReadConnections(object project, Dictionary<string, object> req, Dictionary<string, object> results)
    {
        int limit = IntArg(req, "limit", 200);
        string pageName = StrArg(req, "page", "");
        string deviceFilter = StrArg(req, "device", "");
        bool hasPage = !string.IsNullOrEmpty(pageName);
        bool hasDevice = !string.IsNullOrEmpty(deviceFilter);

        Type finderType = FindType("Eplan.EplApi.DataModel.DMObjectsFinder");
        object finder = Activator.CreateInstance(finderType, new object[] { project });
        try
        {
            Type filterType = FindType("Eplan.EplApi.DataModel.ConnectionsFilter");
            object filter = Activator.CreateInstance(filterType);
            MethodInfo getConns = RequireMethod(finderType, "GetConnections", new string[] { filterType.Name }, false);
            results["boundSignature"] = getConns.ToString();

            IEnumerable found = (IEnumerable)Call(getConns, finder, new object[] { filter });
            if (found == null)
                throw new Exception("GetConnections returned null; refusing to report " +
                    "an unwired project, because that is indistinguishable from " +
                    "connections simply not having been generated.");

            List<object> items = new List<object>();
            Dictionary<object, string> pageNames = new Dictionary<object, string>();
            int total = 0, matched = 0;
            foreach (object conn in found)
            {
                if (conn == null) continue;
                total++;
                if (hasPage)
                {
                    object cpg = TryRead(conn, "Page", null);
                    string cpgName = PageNameCached(cpg, pageNames);
                    if (cpgName != pageName) continue;
                }
                if (hasDevice && !ConnTouchesDevice(conn, deviceFilter)) continue;
                matched++;
                if (items.Count < limit) items.Add(DumpConnection(conn, pageNames));
            }
            results["total"] = total;
            results["matched"] = matched;
            results["returned"] = items.Count;
            results["truncated"] = matched > items.Count;
            results["connections"] = items;
        }
        finally
        {
            if (finder is IDisposable) { try { ((IDisposable)finder).Dispose(); } catch { } }
        }
    }

    static void ExecObjectsRead(object project, Dictionary<string, object> req, Dictionary<string, object> results)
    {
        string kind = StrArg(req, "kind", "");
        int limit = IntArg(req, "limit", 100);
        string[] readSpecs = StrListArg(req, "read") ?? new string[0];

        List<string> wPropList = new List<string>();
        List<string> wOpList = new List<string>();
        List<string> wValList = new List<string>();
        object wRaw;
        if (req.TryGetValue("where", out wRaw) && wRaw is IList)
        {
            foreach (object item in (IList)wRaw)
            {
                Dictionary<string, object> wd = item as Dictionary<string, object>;
                if (wd == null) continue;
                wPropList.Add(StrArg(wd, "prop", ""));
                wOpList.Add(StrArg(wd, "op", "eq"));
                wValList.Add(StrArg(wd, "value", ""));
            }
        }
        string[] wProp = wPropList.ToArray();
        string[] wOp = wOpList.ToArray();
        string[] wVal = wValList.ToArray();

        Type finderType = FindType("Eplan.EplApi.DataModel.DMObjectsFinder");
        object finder = Activator.CreateInstance(finderType, new object[] { project });
        try
        {
            IEnumerable source;
            if (kind == "macrobox")
            {
                Type fType = FindType("Eplan.EplApi.DataModel.PlacementsFilter");
                MethodInfo get = RequireMethod(finderType, "GetPlacements", new string[] { fType.Name }, false);
                List<object> boxes = new List<object>();
                foreach (object o in (IEnumerable)Call(get, finder, new object[] { Activator.CreateInstance(fType) }))
                    if (o != null && o.GetType().Name == "MacroBox") boxes.Add(o);
                source = boxes;
            }
            else
            {
                string filterName = kind == "function" ? "FunctionsFilter"
                    : kind == "connection" ? "ConnectionsFilter" : "PagesFilter";
                string getter = kind == "function" ? "GetFunctions"
                    : kind == "connection" ? "GetConnections" : "GetPages";
                Type fType = FindType("Eplan.EplApi.DataModel." + filterName);
                MethodInfo get = RequireMethod(finderType, getter, new string[] { fType.Name }, false);
                source = (IEnumerable)Call(get, finder, new object[] { Activator.CreateInstance(fType) });
            }
            if (source == null) throw new Exception("No objects returned for kind " + kind + ".");

            Dictionary<string, object[]> propIds = new Dictionary<string, object[]>(StringComparer.Ordinal);
            Dictionary<object, string> pageNames = new Dictionary<object, string>();
            List<object> items = new List<object>();
            int total = 0, matched = 0;

            foreach (object obj in source)
            {
                if (obj == null) continue;
                total++;
                bool ok = true;
                for (int i = 0; i < wProp.Length && ok; i++)
                    ok = Passes(obj, project, propIds, pageNames, wProp[i], wOp[i], wVal[i]);
                if (!ok) continue;
                matched++;
                if (items.Count >= limit) continue;

                Dictionary<string, object> d = new Dictionary<string, object>();
                d["type"] = obj.GetType().Name;
                d["name"] = PropText(obj, "Name");
                object pg = TryRead(obj, "Page", null);
                d["page"] = PageNameCached(pg, pageNames);
                d["handle"] = Handle(obj);

                if (readSpecs.Length > 0)
                {
                    Dictionary<string, object> vals = new Dictionary<string, object>();
                    foreach (string r in readSpecs) vals[r] = ReadText(obj, project, propIds, pageNames, r);
                    d["values"] = vals;
                }
                items.Add(d);
            }

            results["success"] = true;
            results["kind"] = kind;
            results["dry_run"] = true;
            results["total"] = total;
            results["matched"] = matched;
            results["returned"] = items.Count;
            results["truncated"] = matched > items.Count;
            results["changed"] = 0;
            results["failed"] = 0;
            results["objects"] = items;
        }
        finally
        {
            if (finder is IDisposable) { try { ((IDisposable)finder).Dispose(); } catch { } }
        }
    }

    // ------------------------------------------------------------------
    // Page / Connection / Object helpers (exact parity with fallback templates)
    // ------------------------------------------------------------------
    static string PageNameCached(object pg, Dictionary<object, string> pageNames)
    {
        if (pg == null) return null;
        string s;
        if (pageNames.TryGetValue(pg, out s)) return s;
        s = PropText(pg, "Name");
        pageNames[pg] = s;
        return s;
    }

    static object FindPage(object project, string wanted, string targetProj)
    {
        Type finderType = FindType("Eplan.EplApi.DataModel.DMObjectsFinder");
        object finder = Activator.CreateInstance(finderType, new object[] { project });
        try
        {
            Type filterType = FindType("Eplan.EplApi.DataModel.PagesFilter");
            object filter = Activator.CreateInstance(filterType);
            MethodInfo getPages = RequireMethod(finderType, "GetPages", new string[] { filterType.Name }, false);
            IEnumerable pages = (IEnumerable)Call(getPages, finder, new object[] { filter });

            List<string> names = new List<string>();
            foreach (object p in pages)
            {
                if (p == null) continue;
                string n = PropText(p, "Name");
                if (n == wanted)
                {
                    if (targetProj.Length > 0)
                    {
                        MethodInfo lockObj = MethodByShape(p.GetType(), "LockObject", new string[] { }, false);
                        if (lockObj != null) { try { lockObj.Invoke(p, null); } catch { } }
                    }
                    return p;
                }
                if (names.Count < 30 && n != null) names.Add(n);
            }
            throw new Exception("No page named '" + wanted + "' in this project. " +
                "Pages present (up to 30): " + string.Join(" | ", names.ToArray()));
        }
        finally
        {
            if (finder is IDisposable) { try { ((IDisposable)finder).Dispose(); } catch { } }
        }
    }

    static IEnumerable PagePlacements(object page)
    {
        PropertyInfo pi = GetReadable(page.GetType(), "AllPlacements");
        if (pi == null)
            throw new Exception("Page has no readable 'AllPlacements'. Note that " +
                "'Placements' does NOT exist on Page - reading it returns null and " +
                "makes a populated page look empty. " + MemberList(page.GetType(), false));
        object v = pi.GetValue(page, null);
        if (v == null)
            throw new Exception("Page.AllPlacements returned null; refusing to report " +
                "an empty page, because that is indistinguishable from a write that " +
                "did nothing.");
        return (IEnumerable)v;
    }

    static Dictionary<string, object> DumpPlacement(object pl, bool withPins)
    {
        Dictionary<string, object> d = new Dictionary<string, object>();
        List<string> absent = new List<string>();

        d["clrType"] = pl.GetType().Name;
        d["handle"] = Handle(pl);

        object nameVal = TryRead(pl, "Name", absent);
        if (nameVal != null) d["name"] = SafeText(nameVal);

        object loc = TryRead(pl, "Location", absent);
        if (loc != null) d["location"] = PtDict(loc);

        if (pl.GetType().Name == "ConnectionDefinitionPoint")
        {
            try
            {
                object cp = GetReadable(pl.GetType(), "Properties").GetValue(pl, null);
                string[] keys = new string[] { "CONNECTION_DESIGNATION", "CONNECTION_WIRENUMBER", "CONNECTION_WIRECROSSSECTION" };
                string[] names = new string[] { "designation", "wireNumber", "crossSection" };
                for (int k = 0; k < keys.Length; k++)
                {
                    object v = TryRead(cp, keys[k], null);
                    string s = v == null ? "" : SafeText(v);
                    if (!string.IsNullOrEmpty(s)) d[names[k]] = s;
                }
            }
            catch (Exception ex) { absent.Add("Properties (threw: " + Flatten(ex) + ")"); }
        }

        MethodInfo bbox = MethodByShape(pl.GetType(), "GetBoundingBox", new string[] { }, false);
        if (bbox != null)
        {
            try
            {
                object bb = bbox.Invoke(pl, null);
                if (bb is IEnumerable)
                {
                    List<object> pts = new List<object>();
                    foreach (object p in (IEnumerable)bb) if (p != null) pts.Add(PtDict(p));
                    if (pts.Count > 0) d["boundingBox"] = pts;
                }
            }
            catch (Exception ex) { absent.Add("GetBoundingBox (threw: " + Flatten(ex) + ")"); }
        }
        else absent.Add("GetBoundingBox");

        object variant = TryRead(pl, "SymbolVariant", absent);
        if (variant != null)
        {
            Dictionary<string, object> sym = new Dictionary<string, object>();
            object lib = TryRead(variant, "SymbolLibraryName", null);
            object sname = TryRead(variant, "SymbolName", null);
            object vnr = TryRead(variant, "VariantNr", null);
            if (lib != null) sym["library"] = SafeText(lib);
            if (sname != null) sym["name"] = SafeText(sname);
            if (vnr != null) sym["variantNr"] = Convert.ToInt32(vnr);
            if (sym.Count > 0) d["symbol"] = sym;
        }

        if (withPins)
        {
            object cps = TryRead(pl, "GraphicalConnectionPoints", absent);
            if (cps is IEnumerable)
            {
                List<object> pins = new List<object>();
                int idx = 0;
                foreach (object pin in (IEnumerable)cps)
                {
                    if (pin == null) { idx++; continue; }
                    Dictionary<string, object> pd = new Dictionary<string, object>();
                    object pidx = TryRead(pin, "Index", null);
                    pd["index"] = pidx == null ? idx : Convert.ToInt32(pidx);
                    object des = TryRead(pin, "Designation", null);
                    if (des != null) pd["designation"] = SafeText(des);
                    object dir = TryRead(pin, "Direction", null);
                    if (dir != null) pd["direction"] = SafeText(dir);
                    object ploc = TryRead(pin, "Location", null);
                    if (ploc != null) pd["raw"] = PtDict(ploc);
                    pins.Add(pd);
                    idx++;
                }
                d["pins"] = pins;
            }
        }

        if (absent.Count > 0) d["absentMembers"] = absent;
        return d;
    }

    static Dictionary<string, object> ReadPage(object page, int limit, bool withPins, string[] onlyTypes)
    {
        Dictionary<string, object> d = new Dictionary<string, object>();
        d["page"] = PropText(page, "Name");
        d["pageType"] = PropText(page, "PageType");

        object grid = TryRead(page, "GridSize", null);
        if (grid != null) d["gridSize"] = Convert.ToDouble(grid);
        object size = TryRead(page, "Size", null);
        if (size != null) d["size"] = PtDict(size);

        List<object> items = new List<object>();
        int total = 0, matched = 0;
        foreach (object pl in PagePlacements(page))
        {
            if (pl == null) continue;
            total++;
            if (onlyTypes != null && onlyTypes.Length > 0)
            {
                bool keep = false;
                string tn = pl.GetType().Name;
                foreach (string want in onlyTypes)
                    if (string.Equals(tn, want, StringComparison.OrdinalIgnoreCase)) { keep = true; break; }
                if (!keep) continue;
            }
            matched++;
            if (items.Count < limit) items.Add(DumpPlacement(pl, withPins));
        }
        d["placementCount"] = total;
        d["matched"] = matched;
        d["returned"] = items.Count;
        d["truncated"] = matched > items.Count;
        d["placements"] = items;
        if (onlyTypes != null && onlyTypes.Length > 0) d["filteredTo"] = onlyTypes;
        return d;
    }

    static Dictionary<string, object> ConnEnd(object conn, bool start)
    {
        Dictionary<string, object> d = new Dictionary<string, object>();
        List<string> absent = new List<string>();

        object sr = TryRead(conn, start ? "StartSymbolReference" : "EndSymbolReference", absent);
        if (sr != null)
        {
            d["clrType"] = sr.GetType().Name;
            d["handle"] = Handle(sr);
            object nm = TryRead(sr, "Name", null);
            if (nm != null) d["device"] = SafeText(nm);
            object loc = TryRead(sr, "Location", null);
            if (loc != null) d["location"] = PtDict(loc);
        }

        object pin = TryRead(conn, start ? "StartPin" : "EndPin", absent);
        if (pin != null)
        {
            object des = TryRead(pin, "Designation", null);
            if (des != null) d["designation"] = SafeText(des);
            object idx = TryRead(pin, "Index", null);
            if (idx != null) d["pinIndex"] = Convert.ToInt32(idx);
        }

        object idxProp = TryRead(conn, start ? "StartIndex" : "EndIndex", null);
        if (idxProp != null) d["connIndex"] = Convert.ToInt32(idxProp);

        if (absent.Count > 0) d["absentMembers"] = absent;
        return d;
    }

    static object ReadIntProp(object props, string name, Dictionary<string, object> into, string key, List<string> absent)
    {
        PropertyInfo pi = GetPropInfo(props.GetType(), name);
        if (pi == null)
        {
            if (absent != null) absent.Add(name);
            return null;
        }
        object v;
        try { v = pi.GetValue(props, null); }
        catch (Exception ex)
        {
            into[key] = null;
            if (absent != null) absent.Add(name + " (empty or threw: " + Flatten(ex) + ")");
            return null;
        }
        if (v == null) { into[key] = null; return null; }
        try
        {
            long direct = Convert.ToInt64(v);
            into[key] = direct;
            return direct;
        }
        catch (Exception) { }
        string s;
        try { s = v.ToString(); }
        catch (Exception ex)
        {
            into[key] = null;
            if (absent != null) absent.Add(name + " (empty or threw: " + Flatten(ex) + ")");
            return null;
        }
        if (s == null || s.Length == 0) { into[key] = null; return null; }
        long n;
        if (long.TryParse(s.Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture, out n))
        {
            into[key] = n;
            return n;
        }
        into[key] = s;
        if (absent != null) absent.Add(name + " (not an integer: " + s + ")");
        return null;
    }

    static string ConnectionTypeName(long v)
    {
        switch (v)
        {
            case 0: return "Placed";
            case 1: return "Unplaced";
            case 2: return "Net-based";
            case 3: return "Direct (automatic)";
            case 4: return "Multi-line (automatic)";
            case 5: return "Jumper (automatic)";
            case 6: return "Routed";
            case 7: return "Not routed";
            default: return "unknown(" + v + ")";
        }
    }

    static bool ConnTouchesDevice(object conn, string contains)
    {
        if (string.IsNullOrEmpty(contains)) return true;
        for (int i = 0; i < 2; i++)
        {
            object sr = TryRead(conn, i == 0 ? "StartSymbolReference" : "EndSymbolReference", null);
            if (sr == null) continue;
            if (Matches(SafeText(TryRead(sr, "Name", null)), contains)) return true;
        }
        return false;
    }

    static Dictionary<string, object> DumpConnection(object conn, Dictionary<object, string> pageNames)
    {
        Dictionary<string, object> d = new Dictionary<string, object>();
        List<string> absent = new List<string>();

        d["handle"] = Handle(conn);
        d["clrType"] = conn.GetType().Name;

        object pg = TryRead(conn, "Page", absent);
        if (pg != null) d["page"] = PageNameCached(pg, pageNames);

        object kind = TryRead(conn, "KindOfWire", null);
        if (kind != null) d["kindOfWire"] = SafeText(kind);

        object placed = TryRead(conn, "IsPlaced", null);
        if (placed != null) d["isPlaced"] = Convert.ToBoolean(placed);

        d["from"] = ConnEnd(conn, true);
        d["to"] = ConnEnd(conn, false);

        object props = TryRead(conn, "Properties", absent);
        if (props != null)
        {
            foreach (string p in new string[] {
                "CONNECTION_DESIGNATION", "CONNECTION_CABLENAME",
                "CONNECTION_COLORNAME", "CONNECTION_CROSSSECTION" })
            {
                object v = TryRead(props, p, null);
                string s = SafeText(v);
                if (s != null && s.Length > 0) d[p] = s;
            }
            object ct = ReadIntProp(props, "CONNECTION_TYPE", d, "connectionType", absent);
            if (ct != null) d["connectionTypeName"] = ConnectionTypeName(Convert.ToInt64(ct));
            ReadIntProp(props, "CONNECTION_SADDLEJUMPER_SLOT", d, "saddleJumperSlot", absent);
        }

        if (absent.Count > 0) d["absentMembers"] = absent;
        return d;
    }

    static object[] ResolveSpec(object project, Dictionary<string, object[]> ids, string spec)
    {
        object[] hit;
        if (ids.TryGetValue(spec, out hit)) return hit;
        int index = 0;
        string key = spec;
        int colon = spec.LastIndexOf(':');
        int ix;
        if (colon > 0 && int.TryParse(spec.Substring(colon + 1), out ix))
        {
            index = ix;
            key = spec.Substring(0, colon);
        }
        Type anyId = FindType("Eplan.EplApi.DataModel.AnyPropertyId");
        object id;
        int num;
        if (int.TryParse(key, out num)) id = MakeValue(anyId, num);
        else
        {
            try { id = Activator.CreateInstance(anyId, new object[] { project, key }); }
            catch (Exception ex) { throw new Exception("Unknown property '" + key + "': " + Flatten(ex)); }
        }
        hit = new object[] { id, index };
        ids[spec] = hit;
        return hit;
    }

    static object PropValue(object obj, object project, Dictionary<string, object[]> ids, string spec)
    {
        object[] r = ResolveSpec(project, ids, spec);
        object props = RequireReadable(obj.GetType(), "Properties").GetValue(obj, null);
        MethodInfo item = MethodByShape(props.GetType(), "get_Item", new string[] { "AnyPropertyId" }, false);
        if (item == null)
        {
            MethodInfo prop = RequireMethod(props.GetType(), "get_Property", new string[] { "AnyPropertyId", "Int32" }, false);
            return Call(prop, props, new object[] { r[0], r[1] });
        }
        object pv = Call(item, props, new object[] { r[0] });
        if ((int)r[1] == 0) return pv;
        MethodInfo byIndex = RequireMethod(pv.GetType(), "get_Item", new string[] { "Int32" }, false);
        return Call(byIndex, pv, new object[] { r[1] });
    }

    static List<string> Values(object obj, object project, Dictionary<string, object[]> ids,
        Dictionary<object, string> pageNames, string spec)
    {
        List<string> v = new List<string>();
        if (spec == "name") { v.Add(PropText(obj, "Name")); return v; }
        if (spec == "type") { v.Add(obj.GetType().Name); return v; }
        if (spec == "handle") { v.Add(Handle(obj)); return v; }
        if (spec == "page")
        {
            object pg = TryRead(obj, "Page", null);
            v.Add(PageNameCached(pg, pageNames));
            return v;
        }
        if (spec == "area")
        {
            object a = Call(RequireMethod(obj.GetType(), "GetLogicalArea", new string[] { }, false), obj, null);
            object ll = RequireReadable(a.GetType(), "LowerLeft").GetValue(a, null);
            object ur = RequireReadable(a.GetType(), "UpperRight").GetValue(a, null);
            Func<object, string, string> c = (p, n) => ((double)RequireReadable(p.GetType(), n).GetValue(p, null))
                .ToString("0.00", CultureInfo.InvariantCulture);
            v.Add(c(ll, "X") + "," + c(ll, "Y") + "," + c(ur, "X") + "," + c(ur, "Y"));
            return v;
        }
        if (spec == "partNr")
        {
            IEnumerable refs = TryRead(obj, "ArticleReferences", null) as IEnumerable;
            if (refs != null)
                foreach (object ar in refs) v.Add(SafeText(TryRead(ar, "PartNr", null)));
            return v;
        }
        v.Add(SafeText(PropValue(obj, project, ids, spec)));
        return v;
    }

    static bool TestOne(string s, string op, string want)
    {
        if (s == null) s = "";
        if (op == "eq" || op == "ne") return string.Equals(s, want, StringComparison.Ordinal);
        if (op == "contains") return s.IndexOf(want, StringComparison.OrdinalIgnoreCase) >= 0;
        if (op == "startswith") return s.StartsWith(want, StringComparison.Ordinal);
        if (op == "regex") return Regex.IsMatch(s, want);
        throw new Exception("Unknown op " + op);
    }

    static bool Passes(object obj, object project, Dictionary<string, object[]> ids,
        Dictionary<object, string> pageNames, string spec, string op, string want)
    {
        List<string> vals;
        try { vals = Values(obj, project, ids, pageNames, spec); }
        catch { vals = new List<string>(); }
        bool empty = true;
        foreach (string s in vals) if (!string.IsNullOrEmpty(s)) { empty = false; break; }
        if (op == "empty") return empty;
        if (op == "notempty") return !empty;
        bool any = false;
        foreach (string s in vals) if (TestOne(s, op, want)) { any = true; break; }
        return op == "ne" ? !any : any;
    }

    static string ReadText(object obj, object project, Dictionary<string, object[]> ids,
        Dictionary<object, string> pageNames, string spec)
    {
        try
        {
            List<string> vals = Values(obj, project, ids, pageNames, spec);
            return vals.Count == 1 ? vals[0] : string.Join("\u00b6", vals.ToArray());
        }
        catch (Exception ex) { return "ERROR: " + Flatten(ex); }
    }

    // ------------------------------------------------------------------
    // Shared reflection & project helpers
    // ------------------------------------------------------------------
    static string Flatten(Exception ex)
    {
        StringBuilder sb = new StringBuilder();
        Exception e = ex;
        int depth = 0;
        while (e != null && depth < 6)
        {
            if (sb.Length > 0) sb.Append(" <- ");
            sb.Append(e.GetType().Name);
            sb.Append(": ");
            sb.Append(e.Message);
            e = e.InnerException;
            depth++;
        }
        return sb.ToString();
    }

    static bool Matches(string value, string contains)
    {
        if (string.IsNullOrEmpty(contains)) return true;
        if (value == null) return false;
        return value.IndexOf(contains, StringComparison.OrdinalIgnoreCase) >= 0;
    }

    static PropertyInfo GetPropInfo(Type t, string name)
    {
        string ck = t.FullName + "|" + name;
        lock (_metaLock)
        {
            PropertyInfo cached;
            if (_propCache.TryGetValue(ck, out cached)) return cached;
        }
        BindingFlags bf = BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly;
        Type cur = t;
        PropertyInfo found = null;
        while (cur != null)
        {
            PropertyInfo pi = null;
            try { pi = cur.GetProperty(name, bf, null, null, Type.EmptyTypes, null); } catch { }
            if (pi != null) { found = pi; break; }
            try { pi = cur.GetProperty(name, bf); } catch { pi = null; }
            if (pi != null) { found = pi; break; }
            cur = cur.BaseType;
        }
        lock (_metaLock) { _propCache[ck] = found; }
        return found;
    }

    static string PropText(object o, string prop)
    {
        try
        {
            PropertyInfo pi = GetPropInfo(o.GetType(), prop);
            if (pi == null) return null;
            object v = pi.GetValue(o, null);
            return v == null ? null : v.ToString();
        }
        catch { return null; }
    }

    static Type FindType(string fullName)
    {
        lock (_metaLock)
        {
            Type hit;
            if (_typeCache.TryGetValue(fullName, out hit)) return hit;
        }
        if (_asms == null) _asms = AppDomain.CurrentDomain.GetAssemblies();
        foreach (Assembly a in _asms)
        {
            try
            {
                Type t = a.GetType(fullName);
                if (t != null) { lock (_metaLock) { _typeCache[fullName] = t; } return t; }
            }
            catch { }
        }
        string[] candidates = new string[] {
            "Eplan.EplApi.DataModelNetu", "Eplan.EplApi.HEServicesNetu",
            "Eplan.EplApi.DataModelu", "Eplan.EplApi.HEServicesu" };
        foreach (string c in candidates)
        {
            try
            {
                Assembly a = Assembly.Load(c);
                if (a == null) continue;
                Type t = a.GetType(fullName);
                if (t != null)
                {
                    _asms = AppDomain.CurrentDomain.GetAssemblies();
                    lock (_metaLock) { _typeCache[fullName] = t; }
                    return t;
                }
            }
            catch { }
        }
        throw new Exception("Could not resolve type " + fullName + " in any loaded EPLAN assembly.");
    }

    static string MemberList(Type t, bool methods)
    {
        List<string> names = new List<string>();
        Type cur = t;
        BindingFlags bf = BindingFlags.Public | BindingFlags.Instance | BindingFlags.Static | BindingFlags.DeclaredOnly;
        while (cur != null && names.Count < 250)
        {
            if (cur.FullName == "System.Object") break;
            try
            {
                if (methods) { foreach (MethodInfo mi in cur.GetMethods(bf)) if (!names.Contains(mi.Name)) names.Add(mi.Name); }
                else { foreach (PropertyInfo pi in cur.GetProperties(bf)) if (!names.Contains(pi.Name)) names.Add(pi.Name); }
            }
            catch { }
            cur = cur.BaseType;
        }
        names.Sort();
        return t.FullName + " declares " + (methods ? "methods" : "properties") + ": " + string.Join(", ", names.ToArray());
    }

    static PropertyInfo GetPropWalk(Type t, string name, bool needRead, bool needWrite)
    {
        string ck = t.FullName + "|" + name + "|" + (needRead ? "R" : "") + (needWrite ? "W" : "");
        lock (_metaLock)
        {
            PropertyInfo cached;
            if (_walkCache.TryGetValue(ck, out cached)) return cached;
        }
        BindingFlags bf = BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly;
        Type cur = t;
        PropertyInfo found = null;
        while (cur != null)
        {
            PropertyInfo pi = null;
            try { pi = cur.GetProperty(name, bf, null, null, Type.EmptyTypes, null); } catch { pi = null; }
            if (pi == null) { try { pi = cur.GetProperty(name, bf); } catch { pi = null; } }
            if (pi != null && (!needRead || pi.CanRead) && (!needWrite || pi.CanWrite)) { found = pi; break; }
            cur = cur.BaseType;
        }
        lock (_metaLock) { _walkCache[ck] = found; }
        return found;
    }

    static PropertyInfo GetReadable(Type t, string name) { return GetPropWalk(t, name, true, false); }

    static PropertyInfo RequireReadable(Type t, string name)
    {
        PropertyInfo pi = GetReadable(t, name);
        if (pi == null) throw new Exception("No readable property '" + name + "'. " + MemberList(t, false));
        return pi;
    }

    static MethodInfo MethodByShape(Type t, string name, string[] pTypeNames, bool wantStatic)
    {
        string ck = t.FullName + "|" + name + "|" + (wantStatic ? "S" : "I") + "|" + string.Join(",", pTypeNames);
        lock (_metaLock)
        {
            MethodInfo cached;
            if (_methodCache.TryGetValue(ck, out cached)) return cached;
        }
        Type cur = t;
        MethodInfo found = null;
        while (cur != null && found == null)
        {
            BindingFlags bf = BindingFlags.Public | BindingFlags.DeclaredOnly |
                (wantStatic ? BindingFlags.Static : BindingFlags.Instance);
            MethodInfo[] all = null;
            try { all = cur.GetMethods(bf); } catch { all = null; }
            if (all != null)
            {
                foreach (MethodInfo mi in all)
                {
                    if (mi.Name != name) continue;
                    ParameterInfo[] ps = mi.GetParameters();
                    if (ps.Length != pTypeNames.Length) continue;
                    bool ok = true;
                    for (int i = 0; i < ps.Length; i++)
                    {
                        if (pTypeNames[i].Length > 0 && ps[i].ParameterType.Name != pTypeNames[i]) { ok = false; break; }
                    }
                    if (ok) { found = mi; break; }
                }
            }
            cur = cur.BaseType;
        }
        lock (_metaLock) { _methodCache[ck] = found; }
        return found;
    }

    static MethodInfo RequireMethod(Type t, string name, string[] pTypeNames, bool wantStatic)
    {
        MethodInfo mi = MethodByShape(t, name, pTypeNames, wantStatic);
        if (mi == null)
            throw new Exception("No " + (wantStatic ? "static " : "instance ") + name + "(" +
                string.Join(", ", pTypeNames) + ") on " + t.FullName + ". " + MemberList(t, true));
        return mi;
    }

    static object Call(MethodInfo mi, object targetObj, object[] args)
    {
        try { return mi.Invoke(targetObj, args); }
        catch (TargetInvocationException tie) { throw new Exception(mi.DeclaringType.Name + "." + mi.Name + ": " + Flatten(tie.InnerException)); }
    }

    static object TryRead(object o, string name, List<string> absent)
    {
        PropertyInfo pi = GetReadable(o.GetType(), name);
        if (pi == null)
        {
            if (absent != null && !absent.Contains(name)) absent.Add(name);
            return null;
        }
        try { return pi.GetValue(o, null); }
        catch (TargetInvocationException tie) { if (absent != null) absent.Add(name + " (threw: " + Flatten(tie.InnerException) + ")"); return null; }
        catch (Exception ex) { if (absent != null) absent.Add(name + " (threw: " + Flatten(ex) + ")"); return null; }
    }

    static object MakeValue(Type targetType, object raw)
    {
        if (raw == null) throw new Exception("Cannot build a " + targetType.FullName + " from null.");
        Type src = raw.GetType();
        MethodInfo conv = null;
        foreach (MethodInfo mi in targetType.GetMethods(BindingFlags.Public | BindingFlags.Static))
        {
            if (mi.Name != "op_Implicit" && mi.Name != "op_Explicit") continue;
            if (mi.ReturnType != targetType) continue;
            ParameterInfo[] ps = mi.GetParameters();
            if (ps.Length != 1 || ps[0].ParameterType != src) continue;
            conv = mi; break;
        }
        if (conv == null)
            throw new Exception("Cannot build a " + targetType.FullName + " from a " + src.FullName);
        try { return conv.Invoke(null, new object[] { raw }); }
        catch (TargetInvocationException tie) { throw new Exception(Flatten(tie.InnerException)); }
    }

    static Dictionary<string, object> PtDict(object pt)
    {
        Dictionary<string, object> d = new Dictionary<string, object>();
        if (pt == null) return d;
        PropertyInfo px = GetReadable(pt.GetType(), "X");
        PropertyInfo py = GetReadable(pt.GetType(), "Y");
        if (px == null || py == null)
            throw new Exception("Cannot read coordinates off " + pt.GetType().FullName);
        d["x"] = Math.Round(Convert.ToDouble(px.GetValue(pt, null)), 4);
        d["y"] = Math.Round(Convert.ToDouble(py.GetValue(pt, null)), 4);
        return d;
    }

    static string SafeText(object value)
    {
        if (value == null) return null;
        try { return value.ToString(); }
        catch { return null; }
    }

    static string Handle(object o)
    {
        try
        {
            MethodInfo mi = MethodByShape(o.GetType(), "ToStringIdentifier", new string[] { }, false);
            if (mi == null) return null;
            object v = mi.Invoke(o, null);
            return v == null ? null : v.ToString();
        }
        catch { return null; }
    }

    static object ResolveProject(string wanted)
    {
        if (string.IsNullOrEmpty(wanted))
        {
            Type ssType = FindType("Eplan.EplApi.HEServices.SelectionSet");
            object ss = Activator.CreateInstance(ssType);
            MethodInfo getCur = ssType.GetMethod("GetCurrentProject", new Type[] { typeof(bool) });
            object project = getCur.Invoke(ss, new object[] { false });
            if (project == null) throw new Exception("No project is currently open/selected in EPLAN.");
            return project;
        }
        string want = wanted.Replace("/", "\\").Trim().ToUpperInvariant();
        Type pmType = FindType("Eplan.EplApi.DataModel.ProjectManager");
        object pm = Activator.CreateInstance(pmType);
        List<string> open = new List<string>();
        try
        {
            object projects = RequireReadable(pmType, "OpenProjects").GetValue(pm, null);
            foreach (object p in (IEnumerable)projects)
            {
                if (p == null) continue;
                string link = PropText(p, "ProjectLinkFilePath") ?? "";
                string name = PropText(p, "ProjectName") ?? "";
                string norm = link.Replace("/", "\\").Trim().ToUpperInvariant();
                if (norm == want || name.ToUpperInvariant() == want) return p;
                open.Add(link.Length > 0 ? link : name);
            }
        }
        finally
        {
            try { MethodInfo d = pmType.GetMethod("Dispose", Type.EmptyTypes); if (d != null) d.Invoke(pm, null); } catch { }
        }
        throw new Exception("Target project is not open in EPLAN: '" + wanted + "'. Open projects: " +
            (open.Count == 0 ? "(none)" : string.Join(" | ", open.ToArray())));
    }

    static object PickProject(object current, string want)
    {
        if (string.IsNullOrEmpty(want)) return current;
        string w = want.EndsWith(".elk", StringComparison.OrdinalIgnoreCase) ? want.Substring(0, want.Length - 4) : want;
        Type pmType = FindType("Eplan.EplApi.DataModel.ProjectManager");
        object pm = Activator.CreateInstance(pmType);
        List<object> hits = new List<object>();
        List<string> names = new List<string>();
        try
        {
            IEnumerable open = (IEnumerable)RequireReadable(pmType, "OpenProjects").GetValue(pm, null);
            foreach (object p in open)
            {
                if (p == null) continue;
                string full = PropText(p, "ProjectFullName") ?? "";
                string name = PropText(p, "ProjectName") ?? "";
                names.Add(full);
                string bare = full.EndsWith(".elk", StringComparison.OrdinalIgnoreCase) ? full.Substring(0, full.Length - 4) : full;
                if (string.Equals(bare, w, StringComparison.OrdinalIgnoreCase) || string.Equals(name, w, StringComparison.OrdinalIgnoreCase))
                    hits.Add(p);
            }
        }
        finally
        {
            try { MethodInfo d = pmType.GetMethod("Dispose", Type.EmptyTypes); if (d != null) d.Invoke(pm, null); } catch { }
        }
        if (hits.Count == 1) return hits[0];
        throw new Exception((hits.Count == 0 ? "No open project matches '" : "Several open projects match '")
            + want + "'. Open: " + string.Join(" | ", names.ToArray()));
    }

    // ------------------------------------------------------------------
    // Arg extractors + Minimal pure C# 5 recursive-descent JSON parser
    // ------------------------------------------------------------------
    static string StrArg(Dictionary<string, object> d, string k, string def)
    {
        object v;
        if (!d.TryGetValue(k, out v) || v == null) return def;
        return Convert.ToString(v, CultureInfo.InvariantCulture) ?? def;
    }

    static int IntArg(Dictionary<string, object> d, string k, int def)
    {
        object v;
        if (!d.TryGetValue(k, out v) || v == null) return def;
        if (v is int) return (int)v;
        if (v is long) return (int)(long)v;
        if (v is double) return (int)(double)v;
        int parsed;
        return int.TryParse(Convert.ToString(v, CultureInfo.InvariantCulture), out parsed) ? parsed : def;
    }

    static bool BoolArg(Dictionary<string, object> d, string k, bool def)
    {
        object v;
        if (!d.TryGetValue(k, out v) || v == null) return def;
        if (v is bool) return (bool)v;
        return def;
    }

    static string[] StrListArg(Dictionary<string, object> d, string k)
    {
        object v;
        if (!d.TryGetValue(k, out v) || v == null) return null;
        IList list = v as IList;
        if (list == null || list.Count == 0) return null;
        string[] arr = new string[list.Count];
        for (int i = 0; i < list.Count; i++)
            arr[i] = list[i] == null ? "" : Convert.ToString(list[i], CultureInfo.InvariantCulture);
        return arr;
    }

    class MiniJson
    {
        readonly string _s;
        int _i;
        MiniJson(string s) { _s = s; _i = 0; }
        public static object Parse(string s)
        {
            if (string.IsNullOrEmpty(s)) return null;
            return new MiniJson(s).ReadValue();
        }
        void SkipWs() { while (_i < _s.Length && char.IsWhiteSpace(_s[_i])) _i++; }
        object ReadValue()
        {
            SkipWs();
            if (_i >= _s.Length) return null;
            char c = _s[_i];
            if (c == '{') return ReadObject();
            if (c == '[') return ReadArray();
            if (c == '"') return ReadString();
            if (c == 't' && _s.IndexOf("true", _i, StringComparison.Ordinal) == _i) { _i += 4; return true; }
            if (c == 'f' && _s.IndexOf("false", _i, StringComparison.Ordinal) == _i) { _i += 5; return false; }
            if (c == 'n' && _s.IndexOf("null", _i, StringComparison.Ordinal) == _i) { _i += 4; return null; }
            return ReadNumber();
        }
        Dictionary<string, object> ReadObject()
        {
            var dict = new Dictionary<string, object>(StringComparer.Ordinal);
            _i++;
            while (true)
            {
                SkipWs();
                if (_i >= _s.Length || _s[_i] == '}') { if (_i < _s.Length) _i++; break; }
                if (_s[_i] == ',') { _i++; continue; }
                string key = ReadString();
                SkipWs();
                if (_i < _s.Length && _s[_i] == ':') _i++;
                dict[key] = ReadValue();
            }
            return dict;
        }
        List<object> ReadArray()
        {
            var list = new List<object>();
            _i++;
            while (true)
            {
                SkipWs();
                if (_i >= _s.Length || _s[_i] == ']') { if (_i < _s.Length) _i++; break; }
                if (_s[_i] == ',') { _i++; continue; }
                list.Add(ReadValue());
            }
            return list;
        }
        string ReadString()
        {
            _i++;
            StringBuilder sb = new StringBuilder();
            while (_i < _s.Length)
            {
                char c = _s[_i++];
                if (c == '"') break;
                if (c == '\\' && _i < _s.Length)
                {
                    char e = _s[_i++];
                    if (e == '"' || e == '\\' || e == '/') sb.Append(e);
                    else if (e == 'b') sb.Append('\b');
                    else if (e == 'f') sb.Append('\f');
                    else if (e == 'n') sb.Append('\n');
                    else if (e == 'r') sb.Append('\r');
                    else if (e == 't') sb.Append('\t');
                    else if (e == 'u' && _i + 4 <= _s.Length)
                    {
                        sb.Append((char)int.Parse(_s.Substring(_i, 4), NumberStyles.HexNumber, CultureInfo.InvariantCulture));
                        _i += 4;
                    }
                }
                else sb.Append(c);
            }
            return sb.ToString();
        }
        object ReadNumber()
        {
            int start = _i;
            while (_i < _s.Length && "-+0123456789.eE".IndexOf(_s[_i]) >= 0) _i++;
            string tok = _s.Substring(start, _i - start);
            long lv;
            if (long.TryParse(tok, NumberStyles.Integer, CultureInfo.InvariantCulture, out lv)) return lv;
            double dv;
            if (double.TryParse(tok, NumberStyles.Float, CultureInfo.InvariantCulture, out dv)) return dv;
            return 0L;
        }
    }
}
'''


def _ensure_dispatch_file(target_version=None) -> str:
    base = _live_base_dir()
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, "live_dispatch_v1.cs")
    content = prepare_script(_DISPATCH_CS, target_version)
    existing = None
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                existing = f.read()
        except OSError:
            existing = None
    if existing != content:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8-sig") as f:
            f.write(content)
        os.replace(tmp, path)
    return path


def dispatch_live(op: str, payload: dict, timeout: float = 60.0, label: str = None):
    """Execute a supported read-only live query via EplanMcp_LiveDispatch_v1.

    Returns an envelope identical to scripted._execute_script (or TYPED_FAILURES),
    or None to seamlessly fall back to per-call _execute_script.
    """
    global _dispatch_pid, _dispatch_disabled
    if not _live_dispatch_enabled() or _dispatch_disabled:
        return None

    manager, error = _get_connected_manager()
    if error:
        return error

    base = _live_base_dir()
    io_dir = os.path.join(base, "live_io")
    os.makedirs(io_dir, exist_ok=True)
    uid = uuid.uuid4().hex[:12]
    req_path = os.path.join(io_dir, f"req_{uid}.json")
    res_path = os.path.join(io_dir, f"res_{uid}.json")

    req_body = dict(payload)
    req_body["op"] = op
    req_body["target_project"] = target.get()

    try:
        tmp_req = req_path + ".tmp"
        with open(tmp_req, "w", encoding="utf-8") as f:
            json.dump(req_body, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_req, req_path)

        action_cmd = f'{_ACTION_NAME} /reqPath:"{req_path}" /resPath:"{res_path}"'
        current_pid = getattr(manager, "_eplan_pid", None) or id(getattr(manager, "client", None))
        exec_result = None

        if _dispatch_pid == current_pid and current_pid is not None:
            exec_result = manager.execute_action(action_cmd, quiet_mode=False, timeout=timeout, label=label)
            if exec_result.get("errorType") in TYPED_FAILURES:
                return dict(exec_result)

        if not os.path.isfile(res_path):
            with _dispatch_lock:
                if _dispatch_disabled:
                    return None
                exec_result = manager.execute_action(action_cmd, quiet_mode=False, timeout=timeout, label=label)
                if exec_result.get("errorType") in TYPED_FAILURES:
                    return dict(exec_result)
                if os.path.isfile(res_path):
                    _dispatch_pid = current_pid
                else:
                    script_file = _ensure_dispatch_file(getattr(manager, "target_version", None))
                    reg = manager.execute_action(
                        f'RegisterScript /ScriptFile:"{script_file}"',
                        quiet_mode=False,
                        timeout=min(float(timeout), 60.0),
                        label=f"{label or op}_register",
                    )
                    if reg.get("errorType") in TYPED_FAILURES:
                        return dict(reg)
                    exec_result = manager.execute_action(action_cmd, quiet_mode=False, timeout=timeout, label=label)
                    if exec_result.get("errorType") in TYPED_FAILURES:
                        return dict(exec_result)
                    if os.path.isfile(res_path):
                        _dispatch_pid = current_pid
                    else:
                        _dispatch_disabled = True
                        logger.warning(
                            "Persistent live action %s did not produce %s; falling back to per-run ExecuteScript.",
                            _ACTION_NAME, res_path,
                        )
                        return None

        with open(res_path, "r", encoding="utf-8-sig") as f:
            results = json.load(f)

        if isinstance(results, dict) and results.get("success") is False:
            return carry_hang_note(exec_result or {}, {
                "success": False,
                "error": results.get("error") or "the script reported failure",
                "results": results,
            })
        return carry_hang_note(exec_result or {}, {"success": True, "results": results})
    except Exception as exc:  # noqa: BLE001
        logger.warning("live_dispatch failed (%s); falling back to ExecuteScript.", exc)
        return None
    finally:
        for p in (req_path, res_path, req_path + ".tmp"):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
