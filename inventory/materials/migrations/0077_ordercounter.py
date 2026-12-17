from django.db import migrations, models


def start_at_highest(apps, schema_editor):
    Order = apps.get_model('materials', 'Order')
    highest = Order.objects.aggregate(models.Max('order_no'))['order_no__max'] or 0
    apps.get_model('materials', 'OrderCounter').objects.create(pk=1, last=highest)


class Migration(migrations.Migration):

    dependencies = [('materials', '0076_dispatch')]

    operations = [
        migrations.CreateModel(
            name='OrderCounter',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('last', models.PositiveIntegerField(default=0)),
            ],
        ),
        migrations.AlterField(
            model_name='order',
            name='order_no',
            field=models.PositiveIntegerField(editable=False, help_text='Displayed as ORD-####. Assigned on creation and never changed or reused: deleting an order leaves a gap (see OrderCounter).', null=True, unique=True),
        ),
        migrations.RunPython(start_at_highest, migrations.RunPython.noop),
    ]
