"""Pure, explainable SkillGraph Recommendation Engine calculations."""

def evaluate(role, role_catalog, skill_levels, cgpa=0, project_count=0, internship_count=0, certificate_count=0, progress_items=None):
    """Calculate profile-role fit and evidence readiness without database or Flask access."""
    if role not in role_catalog:
        role = next(iter(role_catalog), "")
    config=role_catalog.get(role, {})
    requirements=config.get("skills", {})
    dependency_map=config.get("prerequisites", {})
    tracked={}
    for item in progress_items or []:
        name=str(item.get("item", "")).strip().casefold()
        if name and name not in tracked:
            tracked[name]={"status":str(item.get("status", "Not Started")),"percent":max(0,min(100,int(item.get("percent",0) or 0)))}
    total_weight=sum(max(0.0,float(weight)) for weight in requirements.values())
    weighted_score=0.0
    gaps=[]
    strengths=[]
    levels={}
    for skill,weight_value in requirements.items():
        weight=max(0.0,float(weight_value))
        try: level=max(0,min(int(skill_levels.get(skill,0)),100))
        except (TypeError,ValueError): level=0
        levels[skill]=level
        weighted_score += weight * level
        if level < 60:
            gaps.append({"skill":skill,"level":level,"weight":weight,
                         "priority":weight*(1-level/100),"prerequisites":dependency_map.get(skill,[]),
                         "reason":f"{skill} is required for {role} and your recorded proficiency is {level}%."})
        else:
            strengths.append(skill)
    match=round(weighted_score/total_weight) if total_weight else 0
    for gap in gaps:
        saved=tracked.get(gap["skill"].casefold(), {})
        gap["learning_status"]=saved.get("status", "Not Started")
        gap["learning_percent"]=saved.get("percent", 0)
        if gap["learning_status"] == "Completed":
            gap["learning_percent"]=100
        elif gap["learning_status"] == "In Progress":
            gap["priority"] += .12
            gap["reason"] += f" You have already logged {gap['learning_percent']}% progress; continue this learning item."
        dependents=[name for name,prereqs in dependency_map.items() if gap["skill"] in prereqs and levels.get(name,0)<60]
        bonus=sum(max(0.0,float(requirements.get(name,.5)))*(1-levels.get(name,0)/100)*.15 for name in dependents)
        gap["priority"]=round(gap["priority"]+bonus,3)
        if dependents:
            gap["reason"] += " It also unlocks " + ", ".join(dependents) + "."
    try: academic=min(max(float(cgpa),0),10)*10
    except (TypeError,ValueError): academic=0
    academic=round(academic)
    project_evidence=min(max(int(project_count),0)*12,36)
    internship_evidence=min(max(int(internship_count),0)*18,36)
    certificate_evidence=min(max(int(certificate_count),0)*5,20)
    experience=min(project_evidence+internship_evidence+certificate_evidence,100)
    readiness=round(match*.60+academic*.15+experience*.25)
    gaps.sort(key=lambda item:(-item["priority"],item["skill"].casefold()))

    roadmap=[]
    resources=config.get("resources",[])
    for index,gap in enumerate(gaps[:8]):
        weeks=2 if gap["weight"]<.7 else 3
        roadmap.append({"week":index+1,"skill":gap["skill"],"weeks":weeks,
                        "reason":gap["reason"],"objective":f"Reach at least 60% self-assessed proficiency in {gap['skill']}.",
                        "prerequisites":gap["prerequisites"],"status":gap["learning_status"],"percent":gap["learning_percent"],
                        "practice":(f"Continue the current {gap['skill']} learning plan and record a small project example." if gap["learning_status"]=="In Progress" else f"Complete a small {gap['skill']} exercise and record evidence in a project."),
                        "resources":resources[:2]})

    recommendations=[]
    def add(kind,title,reason):
        if not any(item["title"].casefold()==title.casefold() for item in recommendations):
            recommendations.append({"type":kind,"title":title,"text":reason})
    for gap in gaps[:5]:
        add("Skill","Improve "+gap["skill"],gap["reason"]+" Practice it and add a project example.")
    for title in config.get("projects",[])[:2]:
        add("Project",title,f"A project in this area can provide practical evidence for {role}.")
    for title in config.get("certs",[])[:2]:
        add("Certification",title,f"Consider this learning option after building the related skills for {role}.")

    return {"role":role,"match":match,"readiness":readiness,"gaps":gaps,"strengths":strengths,
            "roadmap":roadmap,"recommendations":recommendations,
            "score_breakdown":{"skill_match":match,"academic_evidence":academic,"experience_evidence":experience,
                               "weights":{"skill_match":0.60,"academic_evidence":0.15,"experience_evidence":0.25},
                               "experience_components":{"projects":project_evidence,"internships":internship_evidence,"certificates":certificate_evidence}},
            "formula":{"skill_match":"sum(role skill weight × recorded proficiency) ÷ sum(role skill weights)",
                       "readiness":"60% skill match + 15% academic score normalized to 10 + 25% capped experience evidence"}}
