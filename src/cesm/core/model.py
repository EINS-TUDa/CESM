"""
Energy System Planning Model in Gurobi Python API

Author: Sina Hajikazemi
Date: 10.10.2023
"""
import logging
import math
from typing import Optional

import gurobipy as gp
from gurobipy import GRB
from pathlib import Path
import sqlite3
from sqlite3 import Connection
import pkg_resources

from cesm.core.data_access import DAO

logger = logging.getLogger(__name__)


class Model():
    def __init__(self, conn: Connection, big_m: float = 1e6) -> None:
        self.big_m = big_m # Model's internal power unit. For cs with base costs that have neither cap_max_unit not cap_max.
        self.model = gp.Model("DEModel")
        self.conn = conn
        self.cursor = self.conn.cursor()
        self.dao = DAO(self.conn)

        self._add_var()
        self._add_constr()
    
    def _add_var(self) -> None:
        model = self.model # alias for readability
        self.vars = {}
        vars = self.vars # alias for readability
        get_set = self.dao.get_set

        # Costs
        vars["TOTEX"] = model.addVar(name="TOTEX")
        vars["CAPEX"] = model.addVar(name="CAPEX")
        vars["OPEX"] = model.addVar(name="OPEX")
        vars["TotalSalvageValue"] = model.addVar(name="SalvageValue")
        vars["DiscountedSalvageValue"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="DiscountedSalvageValue")

        # CO2
        vars["Total_annual_co2_emission"] = model.addVars(get_set("year"), name="Total_annual_co2_emission")
        
        # Power
        vars["Cap_new"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="Cap_new")
        vars["Cap_active"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="Cap_active")
        vars["Cap_res"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="Cap_res")
        vars["Pin"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), get_set("time"), name="Pin")
        vars["Pout"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), get_set("time"), name="Pout")

        # NewlyInstalledUnits is defined for all cs with base costs.
        base_cost_cs = get_set("conversion_subprocess_base_costs")
        vars["NewlyInstalledUnits"] = model.addVars(
            base_cost_cs,
            get_set("year"),
            vtype=GRB.INTEGER,
            name="NewlyInstalledUnits",
        )

        self.build_activation_coef = {}
        for cs in base_cost_cs:
            cap_max_unit = self.dao.get_row("cap_max_unit", cs)
            for y in get_set("year"):
                cap_max = self.dao.get_row("cap_max", cs, y)
                max_cap_new = None if cap_max is None else max(cap_max - self.dao.get_row("cap_res_min", cs, y), 0.0)
                var = vars["NewlyInstalledUnits"][cs, y]
                if cap_max_unit is not None:
                    self.build_activation_coef[cs, y] = (cap_max_unit, "cap_max_unit")
                    if max_cap_new is not None:
                        var.ub = math.ceil(max_cap_new / cap_max_unit - 1e-9)
                else:
                    var.vtype = GRB.BINARY
                    if max_cap_new is not None:
                        self.build_activation_coef[cs, y] = (max_cap_new, "cap_max")
                    else:
                        self.build_activation_coef[cs, y] = (self.big_m, "big_m")

        # Energy
        vars["Eouttot"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="Eouttot")
        vars["Eintot"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="Eintot")
        vars["Eouttime"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), get_set("time"), name="Eouttime")
        vars["Eintime"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), get_set("time"), name="Eintime")
        vars["Enetgen"] = model.addVars(get_set("commodity"), get_set("year"), get_set("time"), name="Enetgen")
        vars["Enetcons"] = model.addVars(get_set("commodity"), get_set("year"), get_set("time"), name="Enetcons")

        # Storage
        vars["E_storage_level"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), get_set("time"), name="E_storage_level")
        vars["E_storage_level_max"] = model.addVars(get_set("conversion_subprocess"), get_set("year"), name="E_storage_level_max")

    def _add_constr(self) -> None:
        model = self.model
        self.constrs = {}
        constrs = self.constrs # alias for readability
        vars = self.vars # alias for readability
        get_row = self.dao.get_row
        iter_row = self.dao.iter_row
        get_set = self.dao.get_set

        # Costs
        constrs["totex"] = model.addConstr(vars["TOTEX"] == vars["CAPEX"] + vars["OPEX"], name="totex")
        capex_terms = gp.quicksum(
            self.dao.get_discount_factor(y)
            * vars["Cap_new"][cs, y] * get_row("capex_cost_power", cs, y)
            for cs in get_set("conversion_subprocess")
            for y in get_set("year")
        )

        capex_terms += gp.quicksum(
            self.dao.get_discount_factor(y)
            * vars["NewlyInstalledUnits"][cs, y] * get_row("capex_cost_base", cs, y)
            for cs in get_set("conversion_subprocess_base_costs")
            for y in get_set("year")
        )

        constrs["capex"] = model.addConstr(
            vars["CAPEX"] == capex_terms - vars["TotalSalvageValue"],
            name="capex",
        )

        constrs["build_activation"] = model.addConstrs(
            (
                vars["Cap_new"][cs, y] <= self.build_activation_coef[cs, y][0] * vars["NewlyInstalledUnits"][cs, y]
                for y in get_set("year")
                for cs in get_set("conversion_subprocess_base_costs")
            ),
            name="build_activation",
        )
        
        def year_gap(y):
            if y == get_set("year")[-1]:
                return 1
            else:
                index = get_set("year").index(y)
                return get_set("year")[index+1] - y

        model.addConstr(
            vars["OPEX"] ==
            sum(
                (
                        vars["Cap_active"][cs, y] * get_row("opex_cost_power", cs, y) +
                        vars["Eouttot"][cs, y] * get_row("opex_cost_energy", cs, y)
                ) * year_gap(y) * self.dao.get_discount_factor(y)
                for cs in get_set("conversion_subprocess")
                for y in get_set("year")
            ) +
            sum(
                get_row("co2_price", y) * vars["Total_annual_co2_emission"][y] *
                year_gap(y) * self.dao.get_discount_factor(y)
                for y in get_set("year")
            ),
            name="opex"
        )

        # Salvage Value
        base_cost_cs_set = set(get_set("conversion_subprocess_base_costs"))

        def salvage_value_rule(cs,y):
            last_year = get_set("year")[-1]
            remaining_fraction = 1 - (last_year - y + 1) / get_row("technical_lifetime", cs)
            salvage_value = vars["Cap_new"][cs,y] * get_row("capex_cost_power",cs,y) * remaining_fraction
            if cs in base_cost_cs_set:
                salvage_value += vars["NewlyInstalledUnits"][cs,y] * get_row("capex_cost_base",cs,y) * remaining_fraction
            discounted_salvage_value = salvage_value * self.dao.get_discount_factor(last_year)
            return discounted_salvage_value
            
        model.addConstrs(
            (
                vars["DiscountedSalvageValue"][cs,y] == salvage_value_rule(cs,y)
                for cs in get_set("conversion_subprocess")
                for y in get_set("year")
                if (get_set("year")[-1] - y) < get_row("technical_lifetime",cs)
            ),
            name = "salvage_value"
        )


        model.addConstr(
            vars["TotalSalvageValue"] == sum(vars["DiscountedSalvageValue"][cs,y] 
                                             for cs in get_set("conversion_subprocess") for y in get_set("year") 
                                            if (get_set("year")[-1] - y) < get_row("technical_lifetime",cs)),
            name = "total_salvage_value"
        )

        # Power Balance
        nondummy_commodities = {co for co in get_set("commodity") if co != "Dummy"}
        constrs["power_balance"] = model.addConstrs(
            (
                sum(vars["Pin"][cs,y,t] for cs in get_set("conversion_subprocess") if cs.cin == co) == 
                sum(vars["Pout"][cs,y,t] for cs in get_set("conversion_subprocess") if cs.cout == co)
                for t in get_set("time")
                for y in get_set("year")
                for co in nondummy_commodities
            ),
            name = "power_balance"
        )
        
        # CO2
        constrs["co2_emission_eq"] = model.addConstrs(
            (
                vars["Total_annual_co2_emission"][y] == sum(get_row("spec_co2", cs, y) * vars["Eouttot"][cs,y] for cs in get_set("conversion_subprocess"))
                for y in get_set("year")
            ),
            name="co2_emission_eq"
        )
        constrs["co2_emission_limit"] = model.addConstrs(
            (
                vars["Total_annual_co2_emission"][y] <= limit
                for (y,limit) in iter_row("annual_co2_limit")
            ),
            name = "co2_emission_limit"
        )
        
        # Power Output Constraints
        def built_units(cs, y):
            return (get_row("cap_res_min", cs, y) > 0) + gp.quicksum(
                vars["NewlyInstalledUnits"][cs, yy] for yy in get_set("year")
                if y - get_row("technical_lifetime", cs) < yy <= y)

        constrs["efficiency"] = model.addConstrs(
            (
                vars["Pout"][cs,y,t] == vars["Pin"][cs,y,t] * get_row("efficiency",cs)
                - (get_row("loss_fixed", cs) * built_units(cs, y) if get_row("loss_fixed", cs) > 0 else 0)
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("conversion_subprocess")
                if cs not in get_set("storage_cs")
            ),
            name = "efficiency_eq"
        )
        constrs["max_power_out"] = model.addConstrs(
            (
                vars["Pout"][cs,y,t] <= vars["Cap_active"][cs,y]
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("conversion_subprocess")
            ),
            name = "max_power_out"
        )
        constrs["re_availability"] = model.addConstrs(
            (
                vars["Pout"][cs,y,t] <= vars["Cap_active"][cs,y] * get_row("availability_profile",cs,t)
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
                for t in get_set("time")
                # for (cs,t, avail) in iter_row("availability_profile")
            ),
            name = "re_availability"
        )
        constrs["technical_availability"] = model.addConstrs(
            (
                vars["Pout"][cs,y,t] <= vars["Cap_active"][cs,y] * get_row("technical_availability",cs)
                for cs in get_set("conversion_subprocess") 
                for y in get_set("year")
                for t in get_set("time")          
            )
        ) 
        # Power Energy Constraints
        constrs["eouttime"] = model.addConstrs(
            (
                vars["Eouttime"][cs,y,t] == vars["Pout"][cs,y,t] * get_row("dt") * get_row("w") 
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("conversion_subprocess")
            ),
            name = "eouttime"
        )
        
        constrs["eintime"] = model.addConstrs(
            (
                vars["Eintime"][cs,y,t] == vars["Pin"][cs,y,t] * get_row("dt") * get_row("w")
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("conversion_subprocess")
            ),
            name = "eintime"
        )

        # Fraction Equations
        constrs["min_cosupply"] = model.addConstrs(
            (
                vars["Eouttime"][cs,y,t] >= out_frac_min * vars["Enetgen"][cs.cout,y,t]
                for t in get_set("time")
                for (cs,y, out_frac_min) in iter_row("out_frac_min")
                if out_frac_min != 0
            ),
            name = "min_cosupply"
        )
        constrs["max_cosupply"] = model.addConstrs(
            (
                vars["Eouttime"][cs,y,t] <= out_frac_max * vars["Enetgen"][cs.cout,y,t]
                for t in get_set("time")
                for (cs,y,out_frac_max) in iter_row("out_frac_max")
            ),
            name = "max_cosupply"
        )
        constrs["min_couse"] = model.addConstrs(
            (
                vars["Eintime"][cs,y,t] >= in_frac_min * vars["Enetcons"][cs.cin,y,t] 
                for t in get_set("time")
                for (cs,y, in_frac_min) in iter_row("in_frac_min")
            ),
            name = "min_couse"
        )
        constrs["max_couse"] = model.addConstrs(
            (
                vars["Eintime"][cs,y,t] <= in_frac_max * vars["Enetcons"][cs.cin,y,t]
                for t in get_set("time")
                for (cs,y,in_frac_max) in iter_row("in_frac_max")
            ),
            name = "max_couse"
        )

        # Capacity
        constrs["max_cap_res"] = model.addConstrs(
            (
                vars["Cap_res"][cs,y] <= get_row("cap_res_max",cs,y)
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
            ),
            name = "max_cap_res"
        )
        constrs["min_cap_res"] = model.addConstrs(
            (
                vars["Cap_res"][cs,y] >= get_row("cap_res_min",cs,y)
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
            ),
            name = "min_cap_res"
        )

        constrs["cap_active"] = model.addConstrs(
            (
                vars["Cap_active"][cs,y] == vars["Cap_res"][cs,y] + sum(vars["Cap_new"][cs,yy] for yy in get_set("year") if yy in range(y-get_row("technical_lifetime",cs)+1, y+1))
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
            ),
            name = "cap_active"
        )
        base_cost_cs_set = set(get_set("conversion_subprocess_base_costs"))

        def demand_peak(cs):
            demands = [d for d in get_set("conversion_subprocess") if d.cin == cs.cout]
            profiles = [[get_row("output_profile", d, t) for t in get_set("time")] for d in demands]
            if not demands or any(d.cout != "Dummy" for d in demands) or any(None in p for p in profiles):
                return 0
            return sum(max(get_row("min_eout", d, y) for y in get_set("year")) * max(p)
                       for d, p in zip(demands, profiles)) / (get_row("dt") * get_row("w"))

        # tightens LP relaxations for faster solving.
        ties = {}
        for cs in get_set("conversion_subprocess"):
            producers = [p for p in get_set("conversion_subprocess") if p.cout == cs.cin]
            if len(producers) == 1 and producers[0] in base_cost_cs_set and demand_peak(cs) > 0:
                ties[cs] = (producers[0], demand_peak(cs))
        constrs["producer_tie"] = model.addConstrs(
            (vars["Cap_active"][cs, y] - vars["Cap_res"][cs, y] <= ties[cs][1] * 1.001 * built_units(ties[cs][0], y)
             for cs in ties for y in get_set("year")),
            name="producer_tie")

        constrs["max_cap_active"] = model.addConstrs(
            (
                vars["Cap_active"][cs, y] <= cap_max
                for cs, y, cap_max in iter_row("cap_max")
                if cap_max is not None
            ),
            name="max_cap_active",
        )

        constrs["min_cap_active"] = model.addConstrs(
            (
                vars["Cap_active"][cs, y] >= cap_min
                for cs, y, cap_min in iter_row("cap_min")
                if cap_min
            ),
            name="min_cap_active",
        )

        # Energy
        constrs["energy_power_out"] = model.addConstrs(
            (
                vars["Eouttot"][cs,y] == sum(vars["Eouttime"][cs,y,t] for t in get_set("time"))
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
            ),
            name = "energy_power_out"
        )
        constrs["energy_power_in"] = model.addConstrs(
            (
                vars["Eintot"][cs,y] == sum(vars["Eintime"][cs,y,t] for t in get_set("time"))
                for y in get_set("year")
                for cs in get_set("conversion_subprocess")
            ),
            name = "energy_power_in"
        )
        constrs["max_energy_out"] = model.addConstrs(
            (
                vars["Eouttot"][cs,y] <= max_eout
                for (cs,y,max_eout) in iter_row("max_eout")
            ),
            name = "max_energy_out"
        )
        constrs["min_energy_out"] = model.addConstrs(
            (
                vars["Eouttot"][cs,y] >= min_eout
                for (cs,y,min_eout) in iter_row("min_eout")
            ),
            name = "min_energy_out"
        )
        profile_rows = {}
        for cs, t, output_profile in iter_row("output_profile"):
            profile_rows.setdefault(cs, []).append((t, output_profile))

        filtered_profiles = []
        for cs, rows in profile_rows.items():
            ordered = sorted(rows, key=lambda x: x[0])
            if len(ordered) > 1:
                relevant = ordered[:-1]
            else:
                relevant = ordered
            for entry in relevant:
                filtered_profiles.append((cs, entry[0], entry[1]))

        constrs["load_shape"] = model.addConstrs(
            (
                vars["Eouttime"][cs, y, t] == output_profile * vars["Eouttot"][cs, y]
                for (cs, t, output_profile) in filtered_profiles
                for y in get_set("year")
            ),
            name="load_shape",
        )
        constrs["net_to_gen"] = model.addConstrs(
            (
                vars["Enetgen"][co,y,t] == sum(vars["Eouttime"][cs,y,t] for cs in get_set("conversion_subprocess") if cs.cout == co)
                for y in get_set("year")
                for t in get_set("time")
                for co in get_set("commodity")
            ),
            name = "net_to_gen"
        )
        constrs["net_to_con"] = model.addConstrs(
            (
                vars["Enetcons"][co,y,t] == sum(vars["Eintime"][cs,y,t] for cs in get_set("conversion_subprocess") if cs.cin == co)
                for y in get_set("year")
                for t in get_set("time")
                for co in get_set("commodity")
            ),
            name = "net_to_con"
        )

        # Storage
        constrs["storage_energy_limit"] = model.addConstrs(
            (
                vars["E_storage_level"][cs,y,t] <= vars["E_storage_level_max"][cs,y]
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("storage_cs")
            ),
            name = "storage_energy_limit"
        )
        constrs["charge_power_limit"] = model.addConstrs(
            (
                vars["Pin"][cs,y,t] <= vars["Cap_active"][cs,y]
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("storage_cs")
            ),
            name = "storage_charge_power_limit"
        )

        # A period is a run of evenly spaced time steps, storage is cyclic within each period.
        time = get_set("time")
        spacing = min((b - a for a, b in zip(time, time[1:])), default=1)
        period_starts = [i for i in range(len(time)) if i == 0 or time[i] - time[i-1] != spacing]
        previous_time_step = {}
        for start, end in zip(period_starts, period_starts[1:] + [len(time)]):
            for i in range(start, end):
                previous_time_step[time[i]] = time[i-1] if i > start else time[end-1]

        constrs["energy_balance"] = model.addConstrs(
            (
                vars["E_storage_level"][cs,y,t] == vars["E_storage_level"][cs,y,previous_time_step[t]]
                + vars["Pin"][cs,y,t] * get_row("dt") * get_row("efficiency_charge",cs) 
                - vars["Pout"][cs,y,t] * get_row("dt") / get_row("efficiency",cs) 
                for y in get_set("year")
                for t in get_set("time")
                for cs in get_set("storage_cs")
            ),
            name = "storage_energy_balance"
        )

        constrs["c_rate_relation"] = model.addConstrs(
            (
                vars["E_storage_level_max"][cs,y] == vars["Cap_active"][cs,y] / get_row("c_rate",cs)
                for y in get_set("year")
                for cs in get_set("storage_cs")
            ),
            name = "c_rate_relation"
        )

        model.setObjective(vars["TOTEX"]+ 0, GRB.MINIMIZE)

    def solve(self, mip_gap: Optional[float] = None) -> None:
        self.model.Params.Crossover = 0
        self.model.Params.Method = 2 # Barrier https://www.gurobi.com/documentation/current/refman/method.html 
        self.model.Params.BarConvTol = 1e-6
        if mip_gap is not None:
            self.model.Params.MIPGap = mip_gap
        #self.model.setParam(GRB.Param.BarConvTol, 1e-7)
        result = self.model.optimize()
        self._check_capacity_limits()
        return result

    def _check_capacity_limits(self, rel_tol: float = 1e-4) -> None:
        """Warn wherever a capacity limit is binding in the solution."""
        if self.model.SolCount == 0:
            return
        fmt = lambda cs, y, name, val, lim: f"{cs.cp} ({cs.cin} -> {cs.cout}), year {y}: {name} = {val:g} (limit {lim:g})"

        big_m_binding = []
        for (cs, y), (m, source) in self.build_activation_coef.items():
            if source != "big_m":
                continue
            cap_new = self.vars["Cap_new"][cs, y].X
            if cap_new >= m * (1 - rel_tol):
                big_m_binding.append(fmt(cs, y, "Cap_new", cap_new, m))
        if big_m_binding:
            logger.warning(
                "Fallback big_m = %g limits newly installed capacity of %d conversion subprocess-year(s); "
                "the solution may be suboptimal. Increase big_m or set cap_max / cap_max_unit:\n  %s",
                self.big_m, len(big_m_binding), "\n  ".join(big_m_binding),
            )

        cap_max_binding = []
        for cs, y, cap_max in self.dao.iter_row("cap_max"):
            if cap_max is None or cap_max <= 0:
                continue
            cap_active = self.vars["Cap_active"][cs, y].X
            if cap_active >= cap_max * (1 - rel_tol):
                cap_max_binding.append(fmt(cs, y, "Cap_active", cap_active, cap_max))
        if cap_max_binding:
            logger.info(
                "cap_max limits active capacity of %d conversion subprocess-year(s):\n  %s",
                len(cap_max_binding), "\n  ".join(cap_max_binding),
            )
    
    def save_output(self) -> None:
        vars = self.vars # alias for readability
        get_set = self.dao.get_set # alias for readability
        cursor = self.cursor # alias for readability
        # Y
        for y in get_set("year"):
            query = f"""
            INSERT INTO output_y (y_id, total_annual_co2_emission)
            SELECT y.id, {vars['Total_annual_co2_emission'][y].X}
            FROM year AS y 
            WHERE y.value = {y};
            """
            cursor.execute(query)
        # CS,Y
        base_cost_cs_set = set(get_set("conversion_subprocess_base_costs"))
        for cs in get_set("conversion_subprocess"):
            for y in get_set("year"):
                cap_new = vars['Cap_new'][cs,y].X
                cap_active = vars['Cap_active'][cs,y].X
                cap_res = vars['Cap_res'][cs,y].X
                eouttot = vars['Eouttot'][cs,y].X
                eintot = vars['Eintot'][cs,y].X
                e_storage_level_max =  vars['E_storage_level_max'][cs,y].X
                dis_salvage_value = vars['DiscountedSalvageValue'][cs,y].X
                newly_installed_units = vars['NewlyInstalledUnits'][cs,y].X if cs in base_cost_cs_set else 0
                if any(item != 0 for item in (cap_new, cap_active, cap_res, eouttot, eintot, e_storage_level_max, dis_salvage_value, newly_installed_units)):
                    query = f"""
                    INSERT INTO output_cs_y (cs_id, y_id, cap_new, cap_active, cap_res, eouttot, eintot, e_storage_level_max, dis_salvage_value, newly_installed_units)
                    SELECT cs.id, y.id, {cap_new}, {cap_active}, {cap_res}, {eouttot}, {eintot}, {e_storage_level_max}, {dis_salvage_value}, {newly_installed_units}
                    FROM conversion_subprocess AS cs
                    JOIN conversion_process AS cp ON cs.cp_id = cp.id
                    JOIN commodity AS cin ON cs.cin_id = cin.id
                    JOIN commodity AS cout ON cs.cout_id = cout.id
                    CROSS JOIN year AS y
                    WHERE cp.name = '{cs.cp}' AND cin.name = '{cs.cin}' AND cout.name = '{cs.cout}' AND y.value = {y};
                    """
                    cursor.execute(query)
        # CS,Y,T
        for cs in get_set("conversion_subprocess"):
            for y in get_set("year"):
                for t in get_set("time"):
                    eouttime = vars["Eouttime"][cs,y,t].X
                    eintime = vars["Eintime"][cs,y,t].X
                    pin = vars["Pin"][cs,y,t].X
                    pout = vars["Pout"][cs,y,t].X
                    e_storage_level = vars["E_storage_level"][cs,y,t].X
                    if any(item != 0 for item in (eouttime, eintime, pin, pout, e_storage_level)):
                        query = f"""
                        INSERT INTO output_cs_y_t (cs_id, y_id, t_id, eouttime, eintime, pin, pout, e_storage_level)
                        SELECT cs.id, y.id, t.id, {vars['Eouttime'][cs,y,t].X}, {vars['Eintime'][cs,y,t].X}, {vars['Pin'][cs,y,t].X}, {vars['Pout'][cs,y,t].X}, {vars['E_storage_level'][cs,y,t].X}
                        FROM conversion_subprocess AS cs
                        JOIN conversion_process AS cp ON cs.cp_id = cp.id
                        JOIN commodity AS cin ON cs.cin_id = cin.id
                        JOIN commodity AS cout ON cs.cout_id = cout.id
                        CROSS JOIN year AS y
                        CROSS JOIN time_step AS t
                        WHERE cp.name = '{cs.cp}' AND cin.name = '{cs.cin}' AND cout.name = '{cs.cout}' AND y.value = {y} AND t.value = {t};
                        """
                        cursor.execute(query)
        # CO,Y,T
        for co in get_set("commodity"):
            for y in get_set("year"):
                for t in get_set("time"):
                    enetgen = vars["Enetgen"][co,y,t].X
                    enetcons = vars["Enetcons"][co,y,t].X
                    if any(item != 0 for item in (enetgen, enetcons)):
                        query = f"""
                        INSERT INTO output_co_y_t (co_id, y_id, t_id, enetgen, enetcons)
                        SELECT co.id, y.id, t.id, {enetgen}, {enetcons}
                        FROM commodity AS co
                        CROSS JOIN year AS y
                        CROSS JOIN time_step AS t
                        WHERE co.name = '{co}' AND y.value = {y} AND t.value = {t};
                        """
                        cursor.execute(query)
        # without index
        query = f"""INSERT INTO output_global (OPEX, CAPEX, TOTEX) VALUES ({vars['OPEX'].X}, {vars['CAPEX'].X}, {vars['TOTEX'].X})"""
        cursor.execute(query)
        self.conn.commit()


# if __name__ == "__main__":
#     techmap_dir_path = Path(".").joinpath("Data", "Techmap") # techmap directory path
#     ts_dir_path = Path(".").joinpath("Data", "TimeSeries") # time series directory path
#     parser = Parser("DEModel",techmap_dir_path=techmap_dir_path, ts_dir_path=ts_dir_path ,scenario = "Base4twk")
#     parser.parse()
#     input = parser.get_input()
#     model = Model(input)
#     model.solve()
    
#     # save results
#     # sol_file_path = Path(".").joinpath("Runs", "sol_DEModel.sol")
#     # model.save_results(sol_file_path=sol_file_path)
